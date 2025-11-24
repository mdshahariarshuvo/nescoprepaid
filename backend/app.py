from collections import defaultdict
from datetime import datetime, timedelta, date, time
import math
import pytz
from functools import wraps
import base64
import json
import os
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
import re

import requests
from bs4 import BeautifulSoup
from dotenv import load_dotenv
from flask import Flask, request, jsonify, send_from_directory
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import func, text
import logging
from apscheduler.schedulers.background import BackgroundScheduler
import threading
import time as time_module

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR.parent / ".env", override=False)
load_dotenv(BASE_DIR / ".env", override=False)

# Timezone configuration (defaults to Dhaka)
TIMEZONE = os.getenv('TIMEZONE', 'Asia/Dhaka')
try:
    TZ = pytz.timezone(TIMEZONE)
except Exception:
    TZ = pytz.timezone('Asia/Dhaka')

def now():
    """Return current time as timezone-aware datetime in configured TZ."""
    return datetime.now(tz=TZ)

# Scheduler configuration: enable internal scheduler and set reminder times
ENABLE_INTERNAL_SCHEDULER = os.getenv('ENABLE_INTERNAL_SCHEDULER', 'true').lower() == 'true'
DAILY_REMINDER_TIME = os.getenv('DAILY_REMINDER_TIME', '06:00')
WEEKLY_DIGEST_DAY = os.getenv('WEEKLY_DIGEST_DAY', 'fri')
WEEKLY_DIGEST_TIME = os.getenv('WEEKLY_DIGEST_TIME', '09:30')
FORECAST_ALERT_TIME = os.getenv('FORECAST_ALERT_TIME', '10:00')

# Forecast settings
FORECAST_WINDOW_DAYS = int(os.getenv('FORECAST_WINDOW_DAYS', '20'))
FORECAST_ALERT_DAYS_THRESHOLD = float(os.getenv('FORECAST_ALERT_DAYS_THRESHOLD', '3'))

# Weekly digest heuristics
WEEKLY_DROP_THRESHOLD = float(os.getenv('WEEKLY_DROP_THRESHOLD', '150'))
WEEKLY_DROP_PERCENT = float(os.getenv('WEEKLY_DROP_PERCENT', '0.25'))
WEEKLY_LOW_BUFFER_PERCENT = float(os.getenv('WEEKLY_LOW_BUFFER_PERCENT', '1.3'))
WEEKLY_LOW_MINIMUM = float(os.getenv('WEEKLY_LOW_MINIMUM', '100'))

app = Flask(__name__)
database_url = os.getenv('DATABASE_URL', 'postgresql://localhost/nesco_bot')
if database_url and database_url.startswith("postgres://"):
    database_url = database_url.replace("postgres://", "postgresql://", 1)
app.config['SQLALCHEMY_DATABASE_URI'] = database_url
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
db = SQLAlchemy(app)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


def _ensure_tables_created() -> None:
    """Ensure database tables (including new ones) exist before handling requests."""
    try:
        with app.app_context():
            db.create_all()
    except Exception:  # noqa: BLE001
        logger.exception('Failed to ensure database tables exist')


_ensure_tables_created()


# In-memory cache for NLP replies: { key: (reply_text, expires_at) }
NLP_CACHE: Dict[str, Any] = {}
NLP_CACHE_LOCK = threading.Lock()
NLP_CACHE_TTL = int(os.getenv('NLP_CACHE_TTL', '60'))  # seconds


# Development helper: allow simple CORS so the frontend (localhost:5173) can reach the API
# This is intentionally permissive for local development. For production, restrict origins.
@app.after_request
def _allow_cors(response):
    response.headers.setdefault('Access-Control-Allow-Origin', '*')
    response.headers.setdefault('Access-Control-Allow-Methods', 'GET,POST,OPTIONS')
    response.headers.setdefault('Access-Control-Allow-Headers', 'Content-Type,Authorization')
    return response

ADMIN_USERNAME = os.getenv('ADMIN_USERNAME', 'shuvo')
ADMIN_PASSWORD = os.getenv('ADMIN_PASSWORD', 'shuvo')
ADMIN_AUTH_ENABLED = os.getenv('ADMIN_AUTH_ENABLED', 'true').lower() == 'true'

HELP_MESSAGE = (
    "📋 Available commands:\n\n"
    "/add - Add a meter\n"
    "/list - List your meters\n"
    "/check - Check all balances\n"
    "/info - Customer info from NESCO\n"
    "/history - Recharge history\n"
    "/consumption - Monthly usage summary\n"
    "/remove - Remove a meter\n"
    "/report - Daily uses report (last 28 days)\n"
    "/daysleft - Estimate how long your balance lasts\n"
    "/minbalance - Set minimum balance alert\n"
    "/reminder - Toggle daily reminder"
)

WELCOME_MESSAGE = (
    "Welcome to NESCO Prepaid Meter Monitor 👋\n\n"
    "I help you track your NESCO prepaid meter balances right from Telegram.\n\n"
    "This bot is developed by Shahariar Shuvo.\n\n"
    f"{HELP_MESSAGE}\n\nSend /help anytime to see this list again."
)

# Messenger integration removed per project configuration. If you later want to
# re-enable Messenger support, re-add the tokens and logic guarded by
# MESSENGER_PAGE_ACCESS_TOKEN and MESSENGER_VERIFY_TOKEN.


# Models
class User(db.Model):
    __tablename__ = 'users'
    id = db.Column(db.Integer, primary_key=True)
    telegram_user_id = db.Column(db.BigInteger, unique=True, nullable=False)
    username = db.Column(db.String(100))
    daily_reminder_enabled = db.Column(db.Boolean, default=True)
    reminder_time = db.Column(db.String(5), default='19:17')
    created_at = db.Column(db.DateTime, default=now)
    meters = db.relationship('Meter', backref='user', lazy=True, cascade='all, delete-orphan')


class Meter(db.Model):
    __tablename__ = 'meters'
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    meter_number = db.Column(db.String(20), nullable=False)
    meter_name = db.Column(db.String(100), nullable=False)
    min_balance = db.Column(db.Float, default=50.0)
    last_balance = db.Column(db.Float)
    last_checked = db.Column(db.DateTime)
    created_at = db.Column(db.DateTime, default=now)
    history = db.relationship('BalanceHistory', backref='meter', lazy=True, cascade='all, delete-orphan')
    snapshots = db.relationship('DailyBalanceSnapshot', backref='meter', lazy=True, cascade='all, delete-orphan')


class BalanceHistory(db.Model):
    __tablename__ = 'balance_history'
    id = db.Column(db.Integer, primary_key=True)
    meter_id = db.Column(db.Integer, db.ForeignKey('meters.id'), nullable=False)
    balance = db.Column(db.Float, nullable=False)
    recorded_at = db.Column(db.DateTime, default=now)


class DailyBalanceSnapshot(db.Model):
    __tablename__ = 'daily_balance_snapshots'
    id = db.Column(db.Integer, primary_key=True)
    meter_id = db.Column(db.Integer, db.ForeignKey('meters.id'), nullable=False)
    snapshot_date = db.Column(db.Date, nullable=False)
    balance = db.Column(db.Float, nullable=False)
    created_at = db.Column(db.DateTime, default=now)
    updated_at = db.Column(db.DateTime, default=now, onupdate=now)

    __table_args__ = (
        db.UniqueConstraint('meter_id', 'snapshot_date', name='uq_meter_snapshot_date'),
    )


def _day_end_local(target_date: date) -> datetime:
    """Return timezone-aware datetime representing the end of the given date (extended to 04:30 AM next day)."""
    # Extend the "day" to include early morning hours of the next day (up to 04:30 AM)
    # This ensures that a reading taken at 02:00 AM on Nov 24 counts as the closing balance for Nov 23.
    next_day = target_date + timedelta(days=1)
    naive_end = datetime.combine(next_day, time(4, 30, 0))
    return TZ.localize(naive_end)


def _ensure_snapshot_for_meter(meter: Meter, balance: float, timestamp: Optional[datetime] = None) -> None:
    """Persist a daily snapshot for the provided meter."""
    ts = (timestamp or now()).astimezone(TZ)
    snapshot_date = ts.date()

    snapshot = DailyBalanceSnapshot.query.filter_by(meter_id=meter.id, snapshot_date=snapshot_date).first()
    if snapshot:
        snapshot.balance = float(balance)
        snapshot.updated_at = now()
        return

    db.session.add(DailyBalanceSnapshot(
        meter_id=meter.id,
        snapshot_date=snapshot_date,
        balance=float(balance),
    ))


def _backfill_snapshots_for_meter(meter: Meter, start_date: date, end_date: date) -> List[Dict[str, Any]]:
    """Ensure snapshots exist for the requested window and return the series."""
    if start_date > end_date:
        return []

    existing = {
        snap.snapshot_date: snap
        for snap in DailyBalanceSnapshot.query.filter(
            DailyBalanceSnapshot.meter_id == meter.id,
            DailyBalanceSnapshot.snapshot_date >= start_date,
            DailyBalanceSnapshot.snapshot_date <= end_date,
        )
    }

    results: List[Dict[str, Any]] = []
    previous_balance: Optional[float] = None

    total_days = (end_date - start_date).days + 1
    for offset in range(total_days):
        target_date = start_date + timedelta(days=offset)
        day_end = _day_end_local(target_date)

        latest_history = (
            BalanceHistory.query
            .filter(
                BalanceHistory.meter_id == meter.id,
                BalanceHistory.recorded_at <= day_end,
            )
            .order_by(BalanceHistory.recorded_at.desc())
            .first()
        )

        snapshot = existing.get(target_date)
        if snapshot:
            if latest_history and float(snapshot.balance) != float(latest_history.balance):
                snapshot.balance = float(latest_history.balance)
                snapshot.updated_at = now()
            previous_balance = float(snapshot.balance)
            results.append({'date': target_date.isoformat(), 'balance': previous_balance})
            continue

        if latest_history:
            previous_balance = float(latest_history.balance)

        if previous_balance is None:
            results.append({'date': target_date.isoformat(), 'balance': None})
            continue

        new_snapshot = DailyBalanceSnapshot(
            meter_id=meter.id,
            snapshot_date=target_date,
            balance=previous_balance,
        )
        db.session.add(new_snapshot)
        existing[target_date] = new_snapshot
        results.append({'date': target_date.isoformat(), 'balance': previous_balance})

    return results


def _collect_daily_report_for_user(user: User, days: int = 60) -> Dict[str, Any]:
    days = max(1, min(days, 62))
    today = now().astimezone(TZ).date()
    start_date = today - timedelta(days=days - 1)
    meters_payload: List[Dict[str, Any]] = []

    for meter in user.meters:
        series = _backfill_snapshots_for_meter(meter, start_date, today)
        forecast = _compute_meter_usage_profile(
            meter,
            series=series,
            window=FORECAST_WINDOW_DAYS,
        )
        meters_payload.append({
            'meter': _serialize_meter(meter),
            'series': series,
            'forecast': forecast,
        })

    return {
        'start_date': start_date.isoformat(),
        'end_date': today.isoformat(),
        'days': days,
        'meters': meters_payload,
    }


def _safe_to_float(value: Any) -> Optional[float]:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        text = str(value).strip().replace(',', '')
        if not text:
            return None
        return float(text)
    except (TypeError, ValueError):
        return None


def _build_sparkline(values: List[float]) -> str:
    if not values:
        return ''
    blocks = '▁▂▃▄▅▆▇█'
    max_value = max(values)
    if max_value <= 0:
        return blocks[0] * len(values)
    scale = len(blocks) - 1
    spark_chars = []
    for value in values:
        if value <= 0:
            spark_chars.append(blocks[0])
            continue
        index = int(round((value / max_value) * scale))
        index = min(max(index, 0), scale)
        spark_chars.append(blocks[index])
    return ''.join(spark_chars)


def _compute_meter_usage_profile(
    meter: Meter,
    series: Optional[List[Dict[str, Any]]] = None,
    window: int = FORECAST_WINDOW_DAYS,
) -> Optional[Dict[str, Any]]:
    if window < 2:
        window = 2

    today = now().astimezone(TZ).date()
    if series is None:
        start_date = today - timedelta(days=window - 1)
        series = _backfill_snapshots_for_meter(meter, start_date, today)

    timeline: List[Tuple[date, float]] = []
    for entry in series or []:
        date_str = entry.get('date')
        balance = _safe_to_float(entry.get('balance'))
        if not date_str or balance is None:
            continue
        try:
            entry_date = datetime.fromisoformat(date_str).date()
        except ValueError:
            continue
        timeline.append((entry_date, balance))

    if not timeline:
        latest_balance = _safe_to_float(meter.last_balance)
        if latest_balance is None:
            return None
        timeline = [(today, latest_balance)]

    timeline.sort(key=lambda item: item[0])
    if len(timeline) > window:
        timeline = timeline[-window:]

    usage_entries: List[Dict[str, Any]] = []
    usage_values: List[float] = []

    for index in range(1, len(timeline)):
        previous_date, previous_balance = timeline[index - 1]
        current_date, current_balance = timeline[index]
        if previous_balance is None or current_balance is None:
            continue
        delta = previous_balance - current_balance
        usage = delta if delta > 0 else 0.0
        usage_values.append(usage)
        usage_entries.append({
            'date': previous_date.isoformat(),
            'usage': round(usage, 2),
        })

    positive_usage = [value for value in usage_values if value > 0]
    average_usage = sum(positive_usage) / len(positive_usage) if positive_usage else 0.0
    latest_balance = timeline[-1][1] if timeline else None

    days_left: Optional[float] = None
    
    # If we have an explicit usage_since_yesterday passed in (not part of this function signature but we can infer or fetch it)
    # Actually, let's rely on the calculated average_usage first.
    # If average_usage is 0 but we have a single day usage (e.g. from check_balances), we might want to use that.
    # However, this function relies on 'series'.
    
    if average_usage > 0 and latest_balance is not None:
        days_left = max(latest_balance / average_usage, 0.0)
    elif latest_balance is not None and usage_values and usage_values[-1] > 0:
         # Fallback: if average is 0 (maybe due to rounding or logic), but last day had usage, use that.
         days_left = max(latest_balance / usage_values[-1], 0.0)

    sparkline = _build_sparkline(usage_values[-window:]) if usage_values else ''

    eta_iso = None
    eta_display = None
    cutoff_date_iso = None
    cutoff_display = None
    if days_left is not None and days_left > 0:
        eta_dt = now().astimezone(TZ) + timedelta(days=days_left)
        eta_iso = eta_dt.isoformat()
        eta_display = eta_dt.strftime('%d %b %Y %I:%M %p')

        cutoff_date = now().astimezone(TZ).date() + timedelta(days=math.ceil(days_left))
        cutoff_dt = TZ.localize(datetime.combine(cutoff_date, time(hour=10, minute=0)))
        cutoff_date_iso = cutoff_date.isoformat()
        cutoff_display = cutoff_dt.strftime('%A, %d %b %Y at %I:%M %p')

    return {
        'window_days': len(timeline),
        'usage_samples': len(usage_entries),
        'usage': usage_entries[-window:],
        'sparkline': sparkline,
        'average_daily_usage': round(average_usage, 2),
        'latest_balance': latest_balance,
        'days_left': round(days_left, 2) if days_left is not None else None,
        'eta_iso': eta_iso,
        'eta_display': eta_display,
        'cutoff_date': cutoff_date_iso,
        'cutoff_display': cutoff_display,
    }


def _calculate_usage_recharge_since(
    meter: Meter,
    since: datetime,
    current_balance: Optional[float] = None,
) -> Tuple[float, float]:
    """Return (usage, recharge) totals since the given timestamp."""
    entries = (
        BalanceHistory.query
        .filter(
            BalanceHistory.meter_id == meter.id,
            BalanceHistory.recorded_at >= since,
        )
        .order_by(BalanceHistory.recorded_at.asc())
        .all()
    )

    previous_entry = (
        BalanceHistory.query
        .filter(
            BalanceHistory.meter_id == meter.id,
            BalanceHistory.recorded_at < since,
        )
        .order_by(BalanceHistory.recorded_at.desc())
        .first()
    )

    balances: List[float] = []

    if previous_entry is not None:
        prev_val = _safe_to_float(previous_entry.balance)
        if prev_val is not None:
            balances.append(prev_val)

    for entry in entries:
        entry_val = _safe_to_float(entry.balance)
        if entry_val is not None:
            balances.append(entry_val)

    if current_balance is not None:
        current_val = _safe_to_float(current_balance)
        if current_val is not None:
            balances.append(current_val)

    if len(balances) < 2:
        return 0.0, 0.0

    usage_total = 0.0
    recharge_total = 0.0
    previous = balances[0]

    for value in balances[1:]:
        delta = value - previous
        if delta < -0.005:
            usage_total += -delta
        elif delta > 0.005:
            recharge_total += delta
        previous = value

    return usage_total, recharge_total


def _analyze_meter_weekly(meter_payload: Dict[str, Any], days: int = 7) -> Optional[Dict[str, Any]]:
    meter_info = meter_payload.get('meter') or {}
    series = meter_payload.get('series') or []
    forecast_info = meter_payload.get('forecast')
    records: List[Tuple[date, float]] = []

    for entry in sorted(series, key=lambda item: item.get('date') or ''):
        date_str = entry.get('date')
        balance = _safe_to_float(entry.get('balance'))
        if not date_str or balance is None:
            continue
        try:
            entry_date = datetime.fromisoformat(date_str).date()
        except ValueError:
            continue
        records.append((entry_date, balance))

    if not records:
        latest_balance = _safe_to_float(meter_info.get('last_balance'))
        if latest_balance is None:
            return None
        return {
            'meter': meter_info,
            'latest_balance': latest_balance,
            'first_balance': latest_balance,
            'total_usage': 0.0,
            'largest_drop': 0.0,
            'largest_drop_pct': None,
            'largest_drop_date': None,
            'total_recharge': 0.0,
            'recent_recharges': [],
            'near_threshold': False,
            'at_threshold': False,
            'min_balance': _safe_to_float(meter_info.get('min_balance')),
            'net_change': 0.0,
            'records': [],
            'insufficient': True,
            'window_days': 0,
            'forecast': forecast_info,
        }

    total_usage = 0.0
    largest_drop = 0.0
    largest_drop_pct: Optional[float] = None
    largest_drop_date: Optional[date] = None
    total_recharge = 0.0
    recent_recharges: List[Tuple[date, float]] = []
    previous_date, previous_balance = records[0]

    for current_date, current_balance in records[1:]:
        delta = current_balance - previous_balance
        if delta < 0:
            usage = -delta
            total_usage += usage
            if usage > largest_drop:
                largest_drop = usage
                largest_drop_date = current_date
                if previous_balance:
                    largest_drop_pct = usage / previous_balance
        elif delta > 0:
            recharge = delta
            total_recharge += recharge
            recent_recharges.append((current_date, recharge))
        previous_date, previous_balance = current_date, current_balance

    latest_balance = records[-1][1]
    first_balance = records[0][1]
    min_balance = _safe_to_float(meter_info.get('min_balance'))

    near_threshold = False
    at_threshold = False
    if latest_balance is not None:
        target = None
        if min_balance is not None and min_balance > 0:
            target = max(min_balance * WEEKLY_LOW_BUFFER_PERCENT, min_balance + WEEKLY_LOW_MINIMUM)
            at_threshold = latest_balance <= min_balance
        else:
            target = WEEKLY_LOW_MINIMUM
        if target is not None:
            near_threshold = latest_balance <= target

    return {
        'meter': meter_info,
        'latest_balance': latest_balance,
        'first_balance': first_balance,
        'total_usage': total_usage,
        'largest_drop': largest_drop,
        'largest_drop_pct': largest_drop_pct,
        'largest_drop_date': largest_drop_date,
        'total_recharge': total_recharge,
        'recent_recharges': recent_recharges[-5:],  # keep recent events only
        'near_threshold': near_threshold,
        'at_threshold': at_threshold,
        'min_balance': min_balance,
        'net_change': latest_balance - first_balance,
        'records': records,
        'insufficient': False,
        'window_days': len(records),
        'forecast': forecast_info,
    }


def _format_meter_label(meter_info: Dict[str, Any]) -> str:
    name = meter_info.get('name') or 'Meter'
    number = meter_info.get('number')
    return f"{name} ({number})" if number else name


def _build_weekly_digest_message(user: User, days: int = 7) -> Optional[str]:
    try:
        report = _collect_daily_report_for_user(user, max(days, 2))
        db.session.commit()
    except Exception:  # noqa: BLE001
        db.session.rollback()
        logger.exception('Failed to collect weekly report for user %s', user.telegram_user_id)
        return None

    analyses: List[Dict[str, Any]] = []
    for meter_payload in report.get('meters', []):
        analysis = _analyze_meter_weekly(meter_payload, days)
        if analysis:
            analyses.append(analysis)

    if not analyses:
        return None

    usable_analyses = [a for a in analyses if not a.get('insufficient')]
    today = now().astimezone(TZ)
    period_start = today.date() - timedelta(days=days - 1)

    big_drops = [
        a for a in usable_analyses
        if (
            a.get('largest_drop', 0.0) >= WEEKLY_DROP_THRESHOLD or
            (a.get('largest_drop_pct') or 0) >= WEEKLY_DROP_PERCENT
        )
    ]
    notable_recharges = [a for a in usable_analyses if a.get('total_recharge', 0.0) > 0.0]
    low_balances = [a for a in usable_analyses if a.get('near_threshold')]

    lines: List[str] = []
    lines.append('📊 Weekly Meter Digest')
    lines.append(f"Week: {period_start.strftime('%d %b')} → {today.date().strftime('%d %b %Y')}")

    greeting_label = user.username
    if not greeting_label and user.meters:
        greeting_label = user.meters[0].meter_name
    if not greeting_label:
        greeting_label = f"User {user.telegram_user_id}"

    lines.append(f"Hi {greeting_label}, here is your last {days} day summary.")
    lines.append('')

    highlight_lines: List[str] = []
    if big_drops:
        drop_labels = [
            f"{_format_meter_label(a['meter'])} (↓{a['largest_drop']:.0f} BDT)"
            for a in big_drops
        ]
        highlight_lines.append('• Sharp usage: ' + ', '.join(drop_labels[:3]))
    if notable_recharges:
        recharge_labels = [
            f"{_format_meter_label(a['meter'])} (+{a['total_recharge']:.0f} BDT)"
            for a in notable_recharges
        ]
        highlight_lines.append('• Recent recharge: ' + ', '.join(recharge_labels[:3]))
    if low_balances:
        low_labels = [
            f"{_format_meter_label(a['meter'])} ({a['latest_balance']:.0f} BDT)"
            for a in low_balances
        ]
        highlight_lines.append('• Near minimum: ' + ', '.join(low_labels[:3]))

    if highlight_lines:
        lines.append('Highlights:')
        lines.extend(highlight_lines)
        lines.append('')

    lines.append('Meter breakdown:')

    for idx, analysis in enumerate(analyses, start=1):
        meter_label = _format_meter_label(analysis['meter'])
        lines.append(f"{idx}. {meter_label}")
        latest_balance = analysis.get('latest_balance')
        records = analysis.get('records') or []
        total_usage = analysis.get('total_usage', 0.0) or 0.0
        total_recharge = analysis.get('total_recharge', 0.0) or 0.0
        window_days = max(1, (analysis.get('window_days') or len(records) or 1) - 1)
        average_usage = total_usage / window_days if window_days else 0.0

        if records:
            start_date, start_balance = records[0]
            if start_balance is not None:
                lines.append(
                    f"   Balance on {start_date.strftime('%d %b')}: {start_balance:.2f} BDT"
                )
            else:
                lines.append("   Balance 7 days ago: Not available")
        else:
            lines.append("   Balance 7 days ago: Not available")

        if total_recharge or (analysis.get('recent_recharges') or []):
            recharge_events = analysis.get('recent_recharges') or []
            if recharge_events:
                events_text = ', '.join(
                    f"{amt:.0f} BDT on {dt.strftime('%d %b')}"
                    for dt, amt in recharge_events
                )
            else:
                events_text = 'None'
            lines.append(f"   Total recharge: {total_recharge:.2f} BDT ({events_text})")
        else:
            lines.append("   Total recharge: 0.00 BDT")

        lines.append(f"   Total usage: {total_usage:.2f} BDT")
        lines.append(f"   Average usage: {average_usage:.2f} BDT/day")

        if latest_balance is not None:
            lines.append(f"   Current balance: {latest_balance:.2f} BDT")
        else:
            lines.append("   Current balance: Not available")

        forecast_info = analysis.get('forecast') or {}
        days_left = _safe_to_float((forecast_info or {}).get('days_left')) if forecast_info else None
        if days_left is not None and days_left > 0:
            eta_label = forecast_info.get('cutoff_display') or forecast_info.get('eta_display') if isinstance(forecast_info, dict) else None
            lines.append(f"   Days left: {days_left:.1f} (est. {eta_label or 'soon'})")
        elif forecast_info:
            lines.append('   Days left: Not enough recent data to estimate')

        if analysis.get('near_threshold'):
            if analysis.get('at_threshold'):
                lines.append('   ⚠️ Balance is at or below your alert threshold.')
            else:
                lines.append('   ⚠️ Balance is approaching your alert threshold.')

        lines.append('')

    return '\n'.join(lines).strip()


def _dispatch_weekly_digest(days: int = 7) -> Dict[str, Any]:
    bot_token = os.getenv('TELEGRAM_BOT_TOKEN')
    if not bot_token:
        return {'success': False, 'error': 'Bot token not configured.'}

    users = User.query.filter(User.telegram_user_id.isnot(None)).all()
    eligible = len(users)
    sent = 0
    skipped = 0
    errors: List[Dict[str, Any]] = []

    for user in users:
        if not user.telegram_user_id:
            skipped += 1
            continue

        message = _build_weekly_digest_message(user, days)
        if not message:
            skipped += 1
            continue

        payload = {
            'chat_id': user.telegram_user_id,
            'text': message,
            'disable_web_page_preview': True,
        }

        try:
            response = requests.post(
                f'https://api.telegram.org/bot{bot_token}/sendMessage',
                json=payload,
                timeout=15,
            )
            if response.ok:
                sent += 1
            else:
                skipped += 1
                errors.append({'user': user.telegram_user_id, 'error': response.text[:200]})
        except requests.RequestException as exc:  # noqa: BLE001
            skipped += 1
            errors.append({'user': user.telegram_user_id, 'error': str(exc)[:200]})

    return {
        'success': True,
        'eligible': eligible,
        'sent': sent,
        'skipped': skipped,
        'errors': errors[:10],
    }


def _dispatch_forecast_alerts(window: int = FORECAST_WINDOW_DAYS) -> Dict[str, Any]:
    bot_token = os.getenv('TELEGRAM_BOT_TOKEN')
    if not bot_token:
        return {'success': False, 'error': 'Bot token not configured.'}

    users = User.query.filter(User.telegram_user_id.isnot(None)).all()
    processed = len(users)
    notified = 0
    skipped = 0
    errors: List[Dict[str, Any]] = []

    for user in users:
        if not user.telegram_user_id:
            skipped += 1
            continue

        warning_lines: List[str] = []
        for meter in user.meters:
            forecast = _compute_meter_usage_profile(meter, window=window)
            if not forecast:
                continue

            average_usage = _safe_to_float(forecast.get('average_daily_usage')) or 0.0
            days_left = _safe_to_float(forecast.get('days_left'))
            latest_balance = _safe_to_float(forecast.get('latest_balance'))

            if average_usage <= 0:
                continue
            if days_left is None or days_left <= 0 or days_left > FORECAST_ALERT_DAYS_THRESHOLD:
                continue

            eta_display = forecast.get('cutoff_display') or forecast.get('eta_display')
            balance_display = latest_balance if latest_balance is not None else 0.0
            label = _format_meter_label({
                'name': meter.meter_name,
                'number': meter.meter_number,
            })
            warning_lines.append(
                f"• {label}\n   Balance: {balance_display:.2f} BDT\n   Avg usage: {average_usage:.2f} BDT/day\n   Estimated cut-off: {eta_display or 'Soon'} (≈ {days_left:.1f} days left)"
            )

        if not warning_lines:
            skipped += 1
            continue

        display_name = user.username or f"User {user.telegram_user_id}"
        message_parts = [
            '⚠️ Proactive Recharge Reminder',
            f"Hi {display_name}, based on the last {min(window, 20)} days of usage these meters may run out soon:",
            '',
            '\n'.join(warning_lines),
            '',
            'Please recharge as soon as possible to avoid service interruption.',
        ]
        payload = {
            'chat_id': user.telegram_user_id,
            'text': '\n'.join(message_parts),
        }

        try:
            response = requests.post(
                f'https://api.telegram.org/bot{bot_token}/sendMessage',
                json=payload,
                timeout=15,
            )
            if response.ok:
                notified += 1
            else:
                skipped += 1
                errors.append({'user': user.telegram_user_id, 'error': response.text[:200]})
        except requests.RequestException as exc:  # noqa: BLE001
            skipped += 1
            errors.append({'user': user.telegram_user_id, 'error': str(exc)[:200]})

    return {
        'success': True,
        'processed': processed,
        'notified': notified,
        'skipped': skipped,
        'errors': errors[:10],
    }


# MessengerProfile model removed (Messenger integration disabled)


def get_or_create_user(telegram_user_id: int) -> User:
    if telegram_user_id is None:
        raise ValueError('telegram_user_id is required')
    user = User.query.filter_by(telegram_user_id=telegram_user_id).first()
    if not user:
        user = User(telegram_user_id=telegram_user_id)
        db.session.add(user)
        db.session.commit()
    return user


def _serialize_meter(meter: Meter) -> Dict[str, Any]:
    return {
        'id': meter.id,
        'name': meter.meter_name,
        'number': meter.meter_number,
        'min_balance': meter.min_balance,
        'last_balance': meter.last_balance,
        'last_checked': meter.last_checked.isoformat() if meter.last_checked else None,
    }


def add_meter_for_user(user: User, meter_number: str, meter_name: str) -> Dict[str, Any]:
    if not meter_number or not meter_name:
        return {'success': False, 'error': 'Missing required fields'}

    existing = Meter.query.filter_by(user_id=user.id, meter_number=meter_number).first()
    if existing:
        return {'success': False, 'error': 'Meter already exists'}

    result = scrape_nesco_balance(meter_number)
    if not result['success']:
        return {'success': False, 'error': f"Cannot verify meter: {result['error']}"}

    meter = Meter(
        user_id=user.id,
        meter_number=meter_number,
        meter_name=meter_name,
        last_balance=result['balance'],
    last_checked=now(),
    )
    db.session.add(meter)
    db.session.flush()

    history = BalanceHistory(meter=meter, balance=result['balance'])
    db.session.add(history)
    _ensure_snapshot_for_meter(meter, result['balance'])
    db.session.commit()

    return {
        'success': True,
        'message': f"✅ Added meter: {meter_name} ({meter_number})\nCurrent balance: {result['balance']} BDT",
    }


def list_meters_for_user(user: User) -> Dict[str, Any]:
    if not user or not user.meters:
        return {
            'success': True,
            'meters': [],
            'message': 'No meters added yet. Use /add to add one.',
        }

    meters_list = [_serialize_meter(meter) for meter in user.meters]
    return {'success': True, 'meters': meters_list}


def check_balances_for_user(user: User) -> Dict[str, Any]:
    if not user or not user.meters:
        return {'success': False, 'error': 'No meters found'}

    results: List[Dict[str, Any]] = []
    # Use a morning cutoff for 'yesterday' balance: last record before today 04:30 AM
    today_local = now().astimezone(TZ)
    try:
        cutoff = TZ.localize(datetime.combine(today_local.date(), time(hour=4, minute=30)))
    except Exception:
        # fallback to 24 hours ago if localization fails
        cutoff = now() - timedelta(days=1)

    for meter in user.meters:
        scrape_result = scrape_nesco_balance(meter.meter_number)

        if scrape_result['success']:
            current_balance = scrape_result['balance']

            # Find the most recent record before today's cutoff (e.g., 04:30 AM)
            yesterday_record = (
                BalanceHistory.query
                .filter(
                    BalanceHistory.meter_id == meter.id,
                    BalanceHistory.recorded_at < cutoff,
                )
                .order_by(BalanceHistory.recorded_at.desc())
                .first()
            )

            yesterday_balance = None
            delta = None
            delta_percent = None
            if yesterday_record:
                yesterday_balance = yesterday_record.balance
                # delta = current - yesterday_balance (positive => increase, negative => decrease)
                delta = float(current_balance) - float(yesterday_balance)
                try:
                    if yesterday_balance:
                        delta_percent = (delta / float(yesterday_balance)) * 100.0
                except Exception:
                    delta_percent = None

            usage_since_yesterday, recharge_since_yesterday = _calculate_usage_recharge_since(
                meter,
                cutoff,
                current_balance,
            )

            meter.last_balance = current_balance
            meter.last_checked = now()
            _ensure_snapshot_for_meter(meter, current_balance)

            history = BalanceHistory(meter_id=meter.id, balance=current_balance)
            db.session.add(history)

            alert = current_balance < meter.min_balance
            forecast = _compute_meter_usage_profile(meter, window=FORECAST_WINDOW_DAYS)

            # Fallback: if forecast didn't find enough history but we just calculated usage_since_yesterday
            if (not forecast or not forecast.get('days_left')) and usage_since_yesterday > 0 and current_balance > 0:
                if not forecast:
                    forecast = {}
                
                # Estimate based on just this last 24h usage
                estimated_days = current_balance / usage_since_yesterday
                forecast['days_left'] = round(estimated_days, 2)
                forecast['average_daily_usage'] = round(usage_since_yesterday, 2)
                
                # Calculate ETA
                eta_dt = now().astimezone(TZ) + timedelta(days=estimated_days)
                forecast['eta_display'] = eta_dt.strftime('%d %b %Y %I:%M %p')
                cutoff_date = now().astimezone(TZ).date() + timedelta(days=math.ceil(estimated_days))
                cutoff_dt = TZ.localize(datetime.combine(cutoff_date, time(hour=10, minute=0)))
                forecast['cutoff_display'] = cutoff_dt.strftime('%A, %d %b %Y at %I:%M %p')

            results.append({
                'name': meter.meter_name,
                'number': meter.meter_number,
                'balance': current_balance,
                'yesterday_balance': yesterday_balance,
                'delta': delta,
                'delta_percent': delta_percent,
                'alert': alert,
                'min_balance': meter.min_balance,
                'usage_since_yesterday': usage_since_yesterday,
                'recharge_since_yesterday': recharge_since_yesterday,
                'forecast': forecast,
            })
        else:
            results.append({
                'name': meter.meter_name,
                'number': meter.meter_number,
                'error': scrape_result['error'],
            })

    db.session.commit()

    return {
        'success': True,
        'results': results,
    'timestamp': now().isoformat(),
    }


def cached_check_balances_for_user(user: User) -> Dict[str, Any]:
    """Return a fast, DB-only snapshot of the last known balances for a user.
    This does NOT perform live scraping — it's intended for quick replies.
    """
    if not user or not user.meters:
        return {'success': False, 'error': 'No meters found'}

    results: List[Dict[str, Any]] = []
    # Use a morning cutoff for 'yesterday' balance in cached responses too
    today_local = now().astimezone(TZ)
    try:
        cutoff = TZ.localize(datetime.combine(today_local.date(), time(hour=4, minute=30)))
    except Exception:
        cutoff = now() - timedelta(days=1)

    for meter in user.meters:
        try:
            current_balance = meter.last_balance
            yesterday_record = (
                BalanceHistory.query
                .filter(
                    BalanceHistory.meter_id == meter.id,
                    BalanceHistory.recorded_at < cutoff,
                )
                .order_by(BalanceHistory.recorded_at.desc())
                .first()
            )

            yesterday_balance = None
            delta = None
            delta_percent = None
            if yesterday_record:
                yesterday_balance = yesterday_record.balance
                if current_balance is not None:
                    try:
                        delta = float(current_balance) - float(yesterday_balance)
                        if yesterday_balance:
                            delta_percent = (delta / float(yesterday_balance)) * 100.0
                    except Exception:
                        delta = None

            alert = False
            if current_balance is not None:
                alert = float(current_balance) < float(meter.min_balance or 0)

            usage_since_yesterday, recharge_since_yesterday = _calculate_usage_recharge_since(
                meter,
                cutoff,
                current_balance,
            )

            forecast = _compute_meter_usage_profile(meter, window=FORECAST_WINDOW_DAYS)

            results.append({
                'name': meter.meter_name,
                'number': meter.meter_number,
                'balance': current_balance,
                'yesterday_balance': yesterday_balance,
                'delta': delta,
                'delta_percent': delta_percent,
                'alert': alert,
                'min_balance': meter.min_balance,
                'last_checked': meter.last_checked.isoformat() if meter.last_checked else None,
                'usage_since_yesterday': usage_since_yesterday,
                'recharge_since_yesterday': recharge_since_yesterday,
                'forecast': forecast,
            })
        except Exception as exc:  # defensive
            logger.exception('Error reading cached balance for meter %s: %s', getattr(meter, 'id', None), exc)
            results.append({'name': meter.meter_name, 'number': meter.meter_number, 'error': 'Failed to read cached balance'})

    return {'success': True, 'results': results, 'timestamp': now().isoformat()}


def remove_meter_for_user(user: User, meter_id: int) -> Dict[str, Any]:
    if not user:
        return {'success': False, 'error': 'User not found'}

    meter = Meter.query.filter_by(id=meter_id, user_id=user.id).first()
    if not meter:
        return {'success': False, 'error': 'Meter not found'}

    meter_name = meter.meter_name
    db.session.delete(meter)
    db.session.commit()

    return {'success': True, 'message': f'✅ Removed meter: {meter_name}'}


def set_min_balance_for_user(user: User, meter_id: int, min_balance: float) -> Dict[str, Any]:
    if not user:
        return {'success': False, 'error': 'User not found'}

    meter = Meter.query.filter_by(id=meter_id, user_id=user.id).first()
    if not meter:
        return {'success': False, 'error': 'Meter not found'}

    meter.min_balance = float(min_balance)
    db.session.commit()

    return {'success': True, 'message': f'✅ Min balance set to {min_balance} BDT for {meter.meter_name}'}


def toggle_reminder_for_user(user: User) -> Dict[str, Any]:
    if not user:
        return {'success': False, 'error': 'User not found'}

    user.daily_reminder_enabled = not user.daily_reminder_enabled
    db.session.commit()

    status = 'enabled' if user.daily_reminder_enabled else 'disabled'
    return {'success': True, 'message': f'✅ Daily reminder {status}'}


def build_usage_report_for_user(user: User) -> Dict[str, Any]:
    if not user or not user.meters:
        return {'success': False, 'error': 'No meters found for this account.'}

    current_time = now()
    month_start = current_time.replace(day=1, hour=0, minute=0, second=0, microsecond=0)

    usage_by_date = defaultdict(float)
    total_usage = 0.0

    for meter in user.meters:
        prev_entry = (
            BalanceHistory.query
            .filter(
                BalanceHistory.meter_id == meter.id,
                BalanceHistory.recorded_at < month_start,
            )
            .order_by(BalanceHistory.recorded_at.desc())
            .first()
        )
        prev_balance = prev_entry.balance if prev_entry else None

        daily_records = (
            BalanceHistory.query
            .filter(
                BalanceHistory.meter_id == meter.id,
                BalanceHistory.recorded_at >= month_start,
            )
            .order_by(BalanceHistory.recorded_at.asc())
            .all()
        )

        last_balance = prev_balance
        last_date = month_start

        for record in daily_records:
            if last_balance is not None:
                usage = last_balance - record.balance
                if usage > 0:
                    day_key = record.recorded_at.strftime('%Y-%m-%d')
                    usage_by_date[day_key] += usage
                    total_usage += usage
            last_balance = record.balance
            last_date = record.recorded_at

    report_rows = [
        {'date': day, 'usage': usage}
        for day, usage in sorted(usage_by_date.items())
    ]

    return {
        'success': True,
        'report': report_rows,
        'total_usage': total_usage,
        'month_label': current_time.strftime('%B %Y'),
        'month_start': month_start.isoformat(),
    }


# Messenger helper functions removed


def _format_meter_list_message(meters: List[Dict[str, Any]]) -> str:
    message_lines = ['📊 Your meters:']
    for idx, meter in enumerate(meters, start=1):
        line = [f"{idx}. {meter['name']} ({meter['number']})"]
        last_balance = meter.get('last_balance')
        min_balance = meter.get('min_balance')
        if last_balance is not None:
            line.append(f"Last balance: {last_balance} BDT")
            try:
                if min_balance is not None and float(last_balance) < float(min_balance):
                    line.append(f"Min balance: {min_balance} BDT")
            except (TypeError, ValueError):
                pass
        elif min_balance is not None:
            # Without a known balance we cannot determine if the threshold applies, so omit it.
            pass
        message_lines.append('\n'.join(line))
    return '\n\n'.join(message_lines)


def _format_balance_results(results: List[Dict[str, Any]]) -> str:
    lines = ['💰 Balance report:']
    total_delta = 0.0
    total_prev = 0.0

    for idx, result in enumerate(results, start=1):
        if result.get('error'):
            lines.append(f"{idx}. {result['name']} ({result['number']}): ❌ {result['error']}")
            continue

        alert = '⚠️' if result.get('alert') else '✅'
        meter_line = [f"{idx}. {alert} {result['name']} ({result['number']})"]

        balance = result.get('balance')
        delta = result.get('delta')
        delta_percent = result.get('delta_percent')

        # Build delta display
        if delta is not None:
            arrow = '↑' if delta > 0 else ('↓' if delta < 0 else '→')
            pct_text = f" ({delta_percent:+.2f}%)" if delta_percent is not None else ''
            meter_line.append(f"Balance: {float(balance):.2f} BDT ({arrow}{abs(delta):.2f} BDT since yesterday{pct_text})")
            total_delta += float(delta)
            if result.get('yesterday_balance') is not None:
                try:
                    total_prev += float(result.get('yesterday_balance') or 0)
                except Exception:
                    pass
        else:
            meter_line.append(f"Balance: {float(balance):.2f} BDT (Yesterday: Not available)")

        if result.get('alert'):
            meter_line.append(f"🚨 Below minimum ({result.get('min_balance')} BDT)!")

        lines.append('\n'.join(meter_line))

    # Insert total change summary if we have any meters
    if total_prev:
        try:
            total_pct = (total_delta / total_prev) * 100.0
            lines.insert(1, f"Total change since yesterday: {total_delta:+.2f} BDT ({total_pct:+.2f}%)")
        except Exception:
            lines.insert(1, f"Total change since yesterday: {total_delta:+.2f} BDT")
    else:
        lines.insert(1, f"Total change since yesterday: {total_delta:+.2f} BDT")

    return '\n\n'.join(lines)


def _format_usage_table(report_rows: List[Dict[str, Any]], total_usage: float, month_label: str) -> str:
    if not report_rows:
        return 'No usage data available yet for this month. Try running a balance check first.'
    header = [f"📅 Usage report for {month_label}", 'Date         Usage (BDT)', '------------------------']
    for row in report_rows:
        header.append(f"{row['date']}   {float(row['usage']):.2f}")
    header.append(f"\nTotal: {float(total_usage):.2f} BDT")
    return '\n'.join(header)


# Messenger state handling removed


# Messenger command handling removed


# Messenger event handler removed


def _admin_unauthorized():
    response = jsonify({'success': False, 'error': 'Unauthorized'})
    response.status_code = 401
    response.headers['WWW-Authenticate'] = 'Basic realm="Admin"'
    return response


def require_admin_auth(view_func):
    @wraps(view_func)
    def wrapper(*args, **kwargs):
        if not ADMIN_AUTH_ENABLED:
            return view_func(*args, **kwargs)
        auth_header = request.headers.get('Authorization')
        if not auth_header or not auth_header.lower().startswith('basic '):
            return _admin_unauthorized()
        try:
            encoded = auth_header.split(' ', 1)[1]
            decoded = base64.b64decode(encoded).decode('utf-8')
            username, _, password = decoded.partition(':')
        except Exception:  # noqa: BLE001
            return _admin_unauthorized()

        if username == ADMIN_USERNAME and password == ADMIN_PASSWORD:
            return view_func(*args, **kwargs)
        return _admin_unauthorized()

    return wrapper

# NESCO scraping configuration
NESCO_PANEL_URL = os.getenv('NESCO_PANEL_URL', 'https://customer.nesco.gov.bd/pre/panel')
BALANCE_INPUT_INDEX = int(os.getenv('NESCO_BALANCE_INPUT_INDEX', '14'))


def _fetch_nesco_panel_html(meter_number: str, submit_type: str) -> BeautifulSoup:
    """Submit a form to the NESCO customer panel and return the resulting HTML soup."""
    session = requests.Session()

    response_panel = session.get(NESCO_PANEL_URL, timeout=15)
    response_panel.raise_for_status()
    soup_panel = BeautifulSoup(response_panel.text, 'html.parser')

    csrf_token = None
    token_input = soup_panel.find('input', {'name': '_token'})
    if token_input:
        csrf_token = (token_input.get('value') or '').strip()
    if not csrf_token:
        meta_token = soup_panel.find('meta', attrs={'name': 'csrf-token'})
        if meta_token:
            csrf_token = (meta_token.get('content') or '').strip()
    if not csrf_token:
        raise RuntimeError('CSRF token not found on NESCO panel page')

    payload = {
        '_token': csrf_token,
        'cust_no': meter_number.strip(),
        'submit': submit_type,
    }

    response_result = session.post(NESCO_PANEL_URL, data=payload, timeout=15)
    response_result.raise_for_status()
    return BeautifulSoup(response_result.text, 'html.parser')


def _extract_label_value_pairs(soup: BeautifulSoup) -> List[Tuple[str, str]]:
    pairs: List[Tuple[str, str]] = []
    for label in soup.find_all('label'):
        label_text = re.sub(r'\s+', ' ', label.get_text(strip=True))
        input_field = label.find_next('input')
        if input_field is None:
            continue
        value = (input_field.get('value') or '').strip()
        pairs.append((label_text, value))
    return pairs


def _derive_customer_summary(pairs: List[Tuple[str, str]]) -> Dict[str, str]:
    values = [value for _, value in pairs]
    index_map = {
        'name': 1,
        'address': 3,
        'office': 5,
        'feeder': 6,
        'meter_number': 8,
        'approved_load_kw': 9,
    }
    summary: Dict[str, str] = {}
    for key, idx in index_map.items():
        if idx < len(values) and values[idx]:
            summary[key] = values[idx]
    return summary


def _extract_table_data(soup: BeautifulSoup) -> Tuple[List[str], List[List[str]]]:
    table = soup.find('table', class_='bfont_post')
    if not table:
        return [], []

    header_row = table.find('thead')
    headers = [th.get_text(strip=True) for th in header_row.find_all('th')] if header_row else []

    body = table.find('tbody')
    rows: List[List[str]] = []
    if body:
        for tr in body.find_all('tr'):
            row = [td.get_text(strip=True) for td in tr.find_all('td')]
            if row:
                rows.append(row)
    return headers, rows


def fetch_nesco_balance(meter_number: str) -> float:
    """Fetch the prepaid balance using the official NESCO customer panel."""
    soup_result = _fetch_nesco_panel_html(meter_number, 'রিচার্জ হিস্ট্রি')

    disabled_inputs = soup_result.find_all('input', {'type': 'text', 'disabled': True})
    if not disabled_inputs:
        raise RuntimeError('No disabled text inputs found in response')

    if BALANCE_INPUT_INDEX >= len(disabled_inputs):
        raise RuntimeError(
            f'BALANCE_INPUT_INDEX {BALANCE_INPUT_INDEX} out of range; found {len(disabled_inputs)} inputs'
        )

    balance_raw = (disabled_inputs[BALANCE_INPUT_INDEX].get('value') or '').strip()
    if not balance_raw:
        raise RuntimeError('Balance field empty or missing')

    return float(balance_raw.replace(',', ''))


def fetch_nesco_customer_info(meter_number: str) -> Dict[str, Any]:
    try:
        soup = _fetch_nesco_panel_html(meter_number, 'রিচার্জ হিস্ট্রি')
        pairs = _extract_label_value_pairs(soup)
        if not pairs:
            raise RuntimeError('Customer information fields not found')

        fields = [{'label': label, 'value': value} for label, value in pairs if value]
        summary = _derive_customer_summary(pairs)

        return {
            'success': True,
            'fields': fields,
            'summary': summary,
        }
    except requests.RequestException as exc:
        logger.error('NESCO customer info request error for %s: %s', meter_number, exc)
        return {'success': False, 'error': f'NESCO request failed: {exc}'}
    except Exception as exc:  # noqa: BLE001
        logger.error('Customer info extraction failed for %s: %s', meter_number, exc)
        return {'success': False, 'error': str(exc)}


def fetch_nesco_recharge_history(meter_number: str) -> Dict[str, Any]:
    try:
        soup = _fetch_nesco_panel_html(meter_number, 'রিচার্জ হিস্ট্রি')
        _headers, rows = _extract_table_data(soup)
        trimmed_rows: List[List[str]] = []
        for row in rows:
            if len(row) >= 14:
                trimmed_rows.append([row[0], row[1], row[8], row[9], row[11], row[12], row[13]])
        if not trimmed_rows:
            raise RuntimeError('Recharge history table not available')

        headers = ['ID', 'Token', 'Power', 'Amount', 'Via', 'Date', 'Status']
        return {'success': True, 'headers': headers, 'rows': trimmed_rows}
    except requests.RequestException as exc:
        logger.error('NESCO recharge history request error for %s: %s', meter_number, exc)
        return {'success': False, 'error': f'NESCO request failed: {exc}'}
    except Exception as exc:  # noqa: BLE001
        logger.error('Recharge history extraction failed for %s: %s', meter_number, exc)
        return {'success': False, 'error': str(exc)}


def fetch_nesco_monthly_consumption(meter_number: str) -> Dict[str, Any]:
    try:
        soup = _fetch_nesco_panel_html(meter_number, 'মাসিক ব্যবহার')
        _headers, rows = _extract_table_data(soup)
        if not rows:
            raise RuntimeError('Monthly consumption table not available')

        headers = ['Year', 'Month', 'Recharge', 'Discount', 'Usage']
        trimmed_rows: List[List[str]] = []
        for row in rows:
            if len(row) < 5:
                continue
            trimmed_rows.append([row[0], row[1], row[2], row[3], row[4]])

        if not trimmed_rows:
            raise RuntimeError('Monthly consumption data missing required columns')

        return {'success': True, 'headers': headers, 'rows': trimmed_rows}
    except requests.RequestException as exc:
        logger.error('NESCO monthly consumption request error for %s: %s', meter_number, exc)
        return {'success': False, 'error': f'NESCO request failed: {exc}'}
    except Exception as exc:  # noqa: BLE001
        logger.error('Monthly consumption extraction failed for %s: %s', meter_number, exc)
        return {'success': False, 'error': str(exc)}


def scrape_nesco_balance(meter_number):
    """Wrapper that returns success/error dictionaries for downstream callers."""
    try:
        balance = fetch_nesco_balance(meter_number)
        return {'success': True, 'balance': balance}
    except requests.RequestException as exc:
        logger.error('NESCO request error for %s: %s', meter_number, exc)
        return {'success': False, 'error': f'NESCO request failed: {exc}'}
    except Exception as exc:  # noqa: BLE001
        logger.error('Balance extraction failed for %s: %s', meter_number, exc)
        return {'success': False, 'error': str(exc)}


def _resolve_user_and_meter(data: Dict[str, Any]) -> Tuple[Optional["User"], Optional["Meter"], Optional[Tuple[Dict[str, Any], int]]]:
    telegram_user_id = data.get('telegram_user_id')
    if telegram_user_id is None:
        return None, None, ({'success': False, 'error': 'telegram_user_id is required'}, 400)

    user = User.query.filter_by(telegram_user_id=telegram_user_id).first()
    if not user:
        return None, None, ({'success': False, 'error': 'User not found'}, 404)

    meter_id = data.get('meter_id')
    meter_number = data.get('meter_number')

    meter: Optional[Meter] = None
    if meter_id is not None:
        meter = Meter.query.filter_by(id=meter_id, user_id=user.id).first()
        if not meter:
            return user, None, ({'success': False, 'error': 'Meter not found'}, 404)
    elif meter_number:
        meter = Meter.query.filter_by(user_id=user.id, meter_number=str(meter_number).strip()).first()
        if not meter:
            return user, None, ({'success': False, 'error': 'Meter not found'}, 404)
    else:
        if len(user.meters) == 1:
            meter = user.meters[0]
        else:
            return user, None, ({'success': False, 'error': 'meter_id or meter_number is required'}, 400)

    return user, meter, None

# API Endpoints
@app.route('/health', methods=['GET'])
def health():
    return jsonify({'status': 'healthy', 'timestamp': now().isoformat()})

@app.route('/webhook/telegram', methods=['POST'])
def telegram_webhook():
    """Main webhook for Telegram bot commands"""
    data = request.json
    command = data.get('command')
    telegram_user_id = data.get('telegram_user_id')

    if telegram_user_id is None:
        return jsonify({'success': False, 'error': 'telegram_user_id is required'}), 400
    
    if command == 'start':
        get_or_create_user(telegram_user_id)
        return jsonify({
            'success': True,
            'message': WELCOME_MESSAGE,
        })

    if command == 'help':
        return jsonify({
            'success': True,
            'message': HELP_MESSAGE,
        })
    
    return jsonify({'success': False, 'error': 'Unknown command'})


# Messenger webhook route removed

@app.route('/api/add-meter', methods=['POST'])
def add_meter():
    """Add a new meter for a user"""
    data = request.json
    telegram_user_id = data.get('telegram_user_id')
    meter_number = data.get('meter_number')
    meter_name = data.get('meter_name')

    if telegram_user_id is None:
        return jsonify({'success': False, 'error': 'telegram_user_id is required'}), 400

    user = get_or_create_user(telegram_user_id)
    result = add_meter_for_user(user, meter_number, meter_name)
    status = 200 if result.get('success') else 400
    return jsonify(result), status

@app.route('/api/list-meters', methods=['POST'])
def list_meters():
    """List all meters for a user"""
    data = request.json
    telegram_user_id = data.get('telegram_user_id')

    if telegram_user_id is None:
        return jsonify({'success': False, 'error': 'telegram_user_id is required'}), 400

    user = User.query.filter_by(telegram_user_id=telegram_user_id).first()
    result = list_meters_for_user(user)
    return jsonify(result)

@app.route('/api/check-balances', methods=['POST'])
def check_balances():
    """Check balances for all user meters"""
    data = request.json
    telegram_user_id = data.get('telegram_user_id')

    if telegram_user_id is None:
        return jsonify({'success': False, 'error': 'telegram_user_id is required'}), 400

    user = User.query.filter_by(telegram_user_id=telegram_user_id).first()
    result = check_balances_for_user(user)
    status = 200 if result.get('success') else 404
    return jsonify(result), status


@app.route('/api/check-balances-nlp', methods=['POST'])
def check_balances_nlp():
    """Fetch balances and return both structured results and an LLM-generated personalized reply.
    Request JSON: { "telegram_user_id": <int>, "language": "bn" }
    """
    data = request.json or {}
    telegram_user_id = data.get('telegram_user_id')
    language = data.get('language', 'bn')

    if telegram_user_id is None:
        return jsonify({'success': False, 'error': 'telegram_user_id is required'}), 400

    user = User.query.filter_by(telegram_user_id=telegram_user_id).first()
    if not user:
        return jsonify({'success': False, 'error': 'User not found'}), 404

    # get structured results
    structured = check_balances_for_user(user)
    if not structured.get('success'):
        return jsonify(structured), 500

    results = structured.get('results', [])

    # Check cache for a recent NLP reply for this user+language
    cache_key = f"nlp:{telegram_user_id}:{language}"
    nlp_reply = None
    now_ts = time_module.time()
    try:
        with NLP_CACHE_LOCK:
            entry = NLP_CACHE.get(cache_key)
            if entry:
                reply_text, expires_at = entry
                if expires_at > now_ts:
                    logger.info('NLP cache hit for %s', cache_key)
                    nlp_reply = reply_text
                else:
                    # expired
                    NLP_CACHE.pop(cache_key, None)
                    logger.info('NLP cache expired for %s', cache_key)
    except Exception:
        logger.exception('Error reading NLP cache')

    # generate NLP reply using ai_agent (best-effort) if not cached
    if nlp_reply is None:
        try:
            from ai_agent import generate_nlp_reply

            user_display = user.username or f"User {user.telegram_user_id}"
            nlp_reply = generate_nlp_reply(user_display, results, language=language)

            # store in cache (if we got a reply)
            if nlp_reply:
                safe_reply = (nlp_reply[:1000]) if isinstance(nlp_reply, str) else None
                expires_at = time_module.time() + NLP_CACHE_TTL
                try:
                    with NLP_CACHE_LOCK:
                        NLP_CACHE[cache_key] = (safe_reply, expires_at)
                        logger.info('Stored NLP reply in cache for %s (ttl=%ds)', cache_key, NLP_CACHE_TTL)
                except Exception:
                    logger.exception('Error writing NLP cache')
        except Exception as exc:  # noqa: BLE001
            logger.exception('Failed to generate nlp reply: %s', exc)
            nlp_reply = None

    response = {
        'success': True,
        'results': results,
        'timestamp': structured.get('timestamp'),
        'nlp_reply': nlp_reply,
    }

    return jsonify(response)


@app.route('/api/check-balances-cached', methods=['POST'])
def check_balances_cached():
    """Return cached (DB-only) balances for fast replies.
    Request JSON: { "telegram_user_id": <int> }
    """
    data = request.json or {}
    telegram_user_id = data.get('telegram_user_id')

    if telegram_user_id is None:
        return jsonify({'success': False, 'error': 'telegram_user_id is required'}), 400

    user = User.query.filter_by(telegram_user_id=telegram_user_id).first()
    if not user:
        return jsonify({'success': False, 'error': 'User not found'}), 404

    result = cached_check_balances_for_user(user)
    status = 200 if result.get('success') else 404
    return jsonify(result), status

@app.route('/api/remove-meter', methods=['POST'])
def remove_meter():
    """Remove a meter"""
    data = request.json
    telegram_user_id = data.get('telegram_user_id')
    meter_id = data.get('meter_id')

    if telegram_user_id is None or meter_id is None:
        return jsonify({'success': False, 'error': 'Missing required fields'}), 400

    user = User.query.filter_by(telegram_user_id=telegram_user_id).first()
    if not user:
        return jsonify({'success': False, 'error': 'User not found'}), 404

    result = remove_meter_for_user(user, meter_id)
    status = 200 if result.get('success') else 404
    return jsonify(result), status

@app.route('/api/set-min-balance', methods=['POST'])
def set_min_balance():
    """Set minimum balance threshold"""
    data = request.json
    telegram_user_id = data.get('telegram_user_id')
    meter_id = data.get('meter_id')
    min_balance = data.get('min_balance')

    if telegram_user_id is None or meter_id is None or min_balance is None:
        return jsonify({'success': False, 'error': 'Missing required fields'}), 400

    user = User.query.filter_by(telegram_user_id=telegram_user_id).first()
    if not user:
        return jsonify({'success': False, 'error': 'User not found'}), 404

    result = set_min_balance_for_user(user, meter_id, min_balance)
    status = 200 if result.get('success') else 404
    return jsonify(result), status

@app.route('/api/toggle-reminder', methods=['POST'])
def toggle_reminder():
    """Toggle daily reminder"""
    data = request.json
    telegram_user_id = data.get('telegram_user_id')

    if telegram_user_id is None:
        return jsonify({'success': False, 'error': 'telegram_user_id is required'}), 400

    user = get_or_create_user(telegram_user_id)
    result = toggle_reminder_for_user(user)
    return jsonify(result)


@app.route('/api/usage-report', methods=['POST'])
def usage_report():
    """Return current month's per-day usage summary for a user."""
    data = request.json or {}
    telegram_user_id = data.get('telegram_user_id')
    if telegram_user_id is None:
        return jsonify({'success': False, 'error': 'telegram_user_id is required'}), 400

    user = User.query.filter_by(telegram_user_id=telegram_user_id).first()
    result = build_usage_report_for_user(user)
    status = 200 if result.get('success') else 404
    return jsonify(result), status


@app.route('/api/v2/daily-balance-report', methods=['POST'])
def daily_balance_report_v2():
    """Provide (and persist) daily balance snapshots for the past N days."""
    data = request.json or {}
    telegram_user_id = data.get('telegram_user_id')
    if telegram_user_id is None:
        return jsonify({'success': False, 'error': 'telegram_user_id is required'}), 400

    try:
        days = int(data.get('days', 60))
    except (TypeError, ValueError):
        return jsonify({'success': False, 'error': 'days must be an integer'}), 400

    user = User.query.filter_by(telegram_user_id=telegram_user_id).first()
    if not user:
        return jsonify({'success': False, 'error': 'User not found'}), 404

    if not user.meters:
        return jsonify({'success': False, 'error': 'No meters found for this user'}), 404

    try:
        payload = _collect_daily_report_for_user(user, days)
        db.session.commit()
    except Exception as exc:  # noqa: BLE001
        db.session.rollback()
        logger.exception('Failed to build daily balance report for user %s', telegram_user_id)
        return jsonify({'success': False, 'error': str(exc)}), 500

    return jsonify({'success': True, **payload})


@app.route('/api/meter/customer-info', methods=['POST'])
def meter_customer_info():
    data = request.json or {}
    _, meter, error = _resolve_user_and_meter(data)
    if error:
        payload, status = error
        return jsonify(payload), status

    if meter is None:
        return jsonify({'success': False, 'error': 'Meter not found'}), 404

    result = fetch_nesco_customer_info(meter.meter_number)
    payload = {
        'meter': _serialize_meter(meter),
        **result,
    }
    status = 200 if result.get('success') else 502
    return jsonify(payload), status


@app.route('/api/meter/recharge-history', methods=['POST'])
def meter_recharge_history():
    data = request.json or {}
    _, meter, error = _resolve_user_and_meter(data)
    if error:
        payload, status = error
        return jsonify(payload), status

    if meter is None:
        return jsonify({'success': False, 'error': 'Meter not found'}), 404

    result = fetch_nesco_recharge_history(meter.meter_number)
    payload = {
        'meter': _serialize_meter(meter),
        **result,
    }
    status = 200 if result.get('success') else 502
    return jsonify(payload), status


@app.route('/api/meter/monthly-consumption', methods=['POST'])
def meter_monthly_consumption():
    data = request.json or {}
    _, meter, error = _resolve_user_and_meter(data)
    if error:
        payload, status = error
        return jsonify(payload), status

    if meter is None:
        return jsonify({'success': False, 'error': 'Meter not found'}), 404

    result = fetch_nesco_monthly_consumption(meter.meter_number)
    payload = {
        'meter': _serialize_meter(meter),
        **result,
    }
    status = 200 if result.get('success') else 502
    return jsonify(payload), status

@app.route('/api/daily-reminder', methods=['GET'])
def daily_reminder():
    """Cron endpoint for daily reminders"""
    users_with_reminders = User.query.filter_by(daily_reminder_enabled=True).all()
    
    reminders_sent = 0
    for user in users_with_reminders:
        if not user.meters:
            continue

        # Build balance message
        try:
            result = check_balances_for_user(user)
            if result.get('success'):
                results = result.get('results', [])

                # Compute total consumption from history (ignoring recharges)
                used_since_yesterday = 0.0
                for r in results:
                    if r.get('error'):
                        continue
                    usage_value = _safe_to_float(r.get('usage_since_yesterday'))
                    if usage_value is not None:
                        used_since_yesterday += max(usage_value, 0.0)

                # Customer display name
                customer_name = user.username or f"User {user.telegram_user_id}"

                # Determine a low balance threshold to display (use smallest min_balance across meters or default)
                thresholds = [float(r.get('min_balance')) for r in results if r.get('min_balance') is not None]
                low_balance_threshold = int(min(thresholds)) if thresholds else int(50)

                # Build the reminder message using the requested template
                date_str = now().strftime('%Y-%m-%d')
                lines = []
                lines.append('🔔 Daily Meter Balance Reminder')
                lines.append('')
                lines.append(f'📅 Date: {date_str}')
                lines.append('')
                lines.append(f'🧾 Total used since yesterday: {used_since_yesterday:.2f} BDT')
                lines.append('')

                for idx, r in enumerate(results, start=1):
                    if r.get('error'):
                        lines.append(f"{idx}) ❌ {r.get('name')} ({r.get('number')}): {r.get('error')}")
                        continue

                    status_icon = '✅' if not r.get('alert') else '⚠️'
                    lines.append(f"{idx}) {status_icon} {customer_name} ({r.get('number')})")
                    lines.append(f"   Current balance: {float(r.get('balance')):.2f} BDT")

                    usage_val = _safe_to_float(r.get('usage_since_yesterday'))
                    recharge_val = _safe_to_float(r.get('recharge_since_yesterday'))
                    if usage_val is not None:
                        lines.append(f"   Used since yesterday: {max(usage_val, 0.0):.2f} BDT")
                    if recharge_val is not None and recharge_val > 0:
                        lines.append(f"   Recharged: {recharge_val:.2f} BDT")

                    forecast = r.get('forecast') if isinstance(r.get('forecast'), dict) else {}
                    days_left = _safe_to_float(forecast.get('days_left')) if forecast else None
                    avg_usage = _safe_to_float(forecast.get('average_daily_usage')) if forecast else None
                    eta_label = forecast.get('cutoff_display') or forecast.get('eta_display') if forecast else None
                    if days_left is not None and days_left > 0:
                        avg_display = f"{avg_usage:.2f}" if avg_usage is not None else "?"
                        lines.append(f"   Forecast: ~{days_left:.1f} days left (avg {avg_display} BDT/day; {eta_label or 'est. soon'})")
                    else:
                        lines.append("   Forecast: Not enough recent usage data")
                    lines.append('')

    

                message = '\n'.join(lines)
            else:
                message = result.get('error', 'Unable to fetch balances right now.')
        except Exception as exc:  # defensive
            logger.exception('Error preparing reminder for user %s: %s', user.telegram_user_id, exc)
            message = 'Unable to fetch your balances right now.'

        sent_any = False

        # Send via Telegram if telegram_user_id available
        try:
            bot_token = os.getenv('TELEGRAM_BOT_TOKEN')
            if bot_token and user.telegram_user_id:
                payload = {
                    'chat_id': user.telegram_user_id,
                    'text': message,
                }
                resp = requests.post(f'https://api.telegram.org/bot{bot_token}/sendMessage', json=payload, timeout=10)
                if resp.ok:
                    sent_any = True
                else:
                    logger.warning('Failed to send Telegram reminder to %s: %s', user.telegram_user_id, resp.text[:200])
        except requests.RequestException as exc:  # noqa: BLE001
            logger.exception('Telegram send error for user %s: %s', user.telegram_user_id, exc)

        # Messenger integration removed: only Telegram reminder sending is performed

        if sent_any:
            reminders_sent += 1
            logger.info('Reminder sent for user %s', user.telegram_user_id)
    
    return jsonify({'success': True, 'reminders_sent': reminders_sent})


@app.route('/api/weekly-digest', methods=['GET'])
def weekly_digest():
    """Trigger weekly digest messages for all users."""
    result = _dispatch_weekly_digest(days=7)
    status = 200 if result.get('success') else 500
    return jsonify(result), status


@app.route('/api/forecast-alerts', methods=['GET'])
def forecast_alerts():
    """Trigger proactive forecast-based recharge alerts."""
    result = _dispatch_forecast_alerts(window=FORECAST_WINDOW_DAYS)
    status = 200 if result.get('success') else 500
    return jsonify(result), status

@app.route('/api/scrape-nesco', methods=['POST'])
def scrape_endpoint():
    """Direct scraping endpoint for testing"""
    data = request.json
    meter_number = data.get('meter_number')
    
    if not meter_number:
        return jsonify({'success': False, 'error': 'meter_number required'}), 400
    
    result = scrape_nesco_balance(meter_number)
    return jsonify(result)


@app.route('/admin/api/stats', methods=['GET'])
@require_admin_auth
def admin_stats():
    """Return aggregated metrics for the admin dashboard."""
    total_users = db.session.query(func.count(User.id)).scalar() or 0
    total_meters = db.session.query(func.count(Meter.id)).scalar() or 0
    reminders_enabled = db.session.query(func.count(User.id)).filter(User.daily_reminder_enabled.is_(True)).scalar() or 0
    active_since = now() - timedelta(days=1)
    active_users_24h = (
        db.session.query(func.count(func.distinct(Meter.user_id)))
        .join(BalanceHistory, BalanceHistory.meter_id == Meter.id)
        .filter(BalanceHistory.recorded_at >= active_since)
        .scalar()
        or 0
    )

    latest_users = (
        User.query.order_by(User.created_at.desc()).limit(5).all()
    )
    latest_meters = (
        Meter.query.order_by(Meter.created_at.desc()).limit(5).all()
    )
    recent_activity = (
        BalanceHistory.query.order_by(BalanceHistory.recorded_at.desc()).limit(5).all()
    )

    all_users = User.query.order_by(User.created_at.asc()).all()

    user_meter_overview: List[Dict[str, Any]] = []
    for user in all_users:
        display_name = user.username or f"User {user.telegram_user_id}"
        meter_entries: List[Dict[str, Any]] = []
        for meter in user.meters:
            meter_entries.append({
                'id': meter.id,
                'name': meter.meter_name,
                'number': meter.meter_number,
                'owner': display_name,
            })
        user_meter_overview.append({
            'user_id': user.id,
            'username': user.username,
            'telegram_user_id': user.telegram_user_id,
            'meters': meter_entries,
        })

    total_storage_bytes = 0
    try:
        size_result = db.session.execute(text("SELECT pg_database_size(current_database())")).scalar()
        if size_result is not None:
            total_storage_bytes = int(size_result)
    except Exception as exc:  # noqa: BLE001
        logger.warning('Unable to compute database size: %s', exc)

    def serialize_user(user: User):
        return {
            'id': user.id,
            'username': user.username,
            'telegram_user_id': user.telegram_user_id,
            'created_at': user.created_at.isoformat() if user.created_at else None,
        }

    def serialize_meter(meter: Meter):
        owner = meter.user.username if meter.user and meter.user.username else f"User {meter.user.telegram_user_id}" if meter.user else 'Unknown'
        return {
            'id': meter.id,
            'name': meter.meter_name,
            'number': meter.meter_number,
            'owner': owner,
            'created_at': meter.created_at.isoformat() if meter.created_at else None,
        }

    def serialize_activity(entry: BalanceHistory):
        meter = Meter.query.get(entry.meter_id)
        user_label = meter.user.username if meter and meter.user and meter.user.username else f"User {meter.user.telegram_user_id}" if meter and meter.user else 'Unknown'
        return {
            'id': entry.id,
            'meter_name': meter.meter_name if meter else 'Unknown',
            'meter_number': meter.meter_number if meter else 'N/A',
            'user': user_label,
            'balance': entry.balance,
            'recorded_at': entry.recorded_at.isoformat() if entry.recorded_at else None,
        }

    return jsonify({
        'success': True,
        'stats': {
            'total_users': total_users,
            'total_meters': total_meters,
            'reminders_enabled': reminders_enabled,
            'active_users_24h': active_users_24h,
            'total_storage_bytes': total_storage_bytes,
            'latest_users': [serialize_user(u) for u in latest_users],
            'latest_meters': [serialize_meter(m) for m in latest_meters],
            'recent_activity': [serialize_activity(a) for a in recent_activity],
            'user_meter_overview': user_meter_overview,
        }
    })


@app.route('/admin/api/broadcast', methods=['POST'])
@require_admin_auth
def admin_broadcast():
    data = request.json or {}
    message = (data.get('message') or '').strip()
    if not message:
        return jsonify({'success': False, 'error': 'Message is required.'}), 400

    bot_token = os.getenv('TELEGRAM_BOT_TOKEN')
    if not bot_token:
        return jsonify({'success': False, 'error': 'Bot token not configured.'}), 500

    users = User.query.with_entities(User.telegram_user_id).all()
    total_targets = len(users)
    sent = 0
    failures = 0
    errors: list[dict[str, str | int]] = []

    for (telegram_user_id,) in users:
        if not telegram_user_id:
            continue
        payload = {
            'chat_id': telegram_user_id,
            'text': message,
        }
        try:
            resp = requests.post(
                f'https://api.telegram.org/bot{bot_token}/sendMessage',
                json=payload,
                timeout=10,
            )
            if resp.ok:
                sent += 1
            else:
                failures += 1
                errors.append({'user': telegram_user_id, 'error': resp.text[:200]})
        except requests.RequestException as exc:  # noqa: BLE001
            failures += 1
            errors.append({'user': telegram_user_id, 'error': str(exc)[:200]})

    return jsonify({
        'success': True,
        'requested': total_targets,
        'sent': sent,
        'failed': failures,
        'errors': errors[:10],
    })


@app.route('/admin/api/message-user', methods=['POST'])
@require_admin_auth
def admin_message_user():
    data = request.json or {}
    telegram_user_id = data.get('telegram_user_id')
    message = (data.get('message') or '').strip()

    if telegram_user_id is None or telegram_user_id == "":
        return jsonify({'success': False, 'error': 'telegram_user_id is required.'}), 400
    if not message:
        return jsonify({'success': False, 'error': 'Message is required.'}), 400

    try:
        telegram_user_id_int = int(str(telegram_user_id).strip())
    except (TypeError, ValueError):
        return jsonify({'success': False, 'error': 'telegram_user_id must be a number.'}), 400

    bot_token = os.getenv('TELEGRAM_BOT_TOKEN')
    if not bot_token:
        return jsonify({'success': False, 'error': 'Bot token not configured.'}), 500

    user = User.query.filter_by(telegram_user_id=telegram_user_id_int).first()
    if not user:
        return jsonify({'success': False, 'error': 'Target user not found.'}), 404

    payload = {
        'chat_id': telegram_user_id_int,
        'text': message,
    }

    try:
        resp = requests.post(
            f'https://api.telegram.org/bot{bot_token}/sendMessage',
            json=payload,
            timeout=10,
        )
        if not resp.ok:
            return jsonify({'success': False, 'error': resp.text[:200]}), 502
    except requests.RequestException as exc:  # noqa: BLE001
        return jsonify({'success': False, 'error': str(exc)[:200]}), 502

    return jsonify({'success': True, 'sent': 1, 'telegram_user_id': telegram_user_id_int})


@app.route('/admin/api/weekly-digest', methods=['POST'])
@require_admin_auth
def admin_weekly_digest():
    data = request.json or {}
    days = data.get('days', 7)
    try:
        days_int = int(days)
    except (TypeError, ValueError):
        days_int = 7

    result = _dispatch_weekly_digest(days=max(2, min(days_int, 62)))
    status = 200 if result.get('success') else 500
    return jsonify(result), status

@app.route('/', defaults={'path': ''})
@app.route('/<path:path>')
def serve(path):
    if path != "" and os.path.exists(os.path.join(BASE_DIR.parent, 'dist', path)):
        return send_from_directory(os.path.join(BASE_DIR.parent, 'dist'), path)
    else:
        return send_from_directory(os.path.join(BASE_DIR.parent, 'dist'), 'index.html')


if __name__ == '__main__':
    with app.app_context():
        db.create_all()
    # Start internal scheduler to dispatch reminders if enabled
    if ENABLE_INTERNAL_SCHEDULER:
        try:
            hour, minute = DAILY_REMINDER_TIME.split(':')
            hour = int(hour)
            minute = int(minute)
        except Exception:
            hour, minute = 6, 0

        try:
            weekly_hour, weekly_minute = WEEKLY_DIGEST_TIME.split(':')
            weekly_hour = int(weekly_hour)
            weekly_minute = int(weekly_minute)
        except Exception:
            weekly_hour, weekly_minute = 9, 30

        try:
            forecast_hour, forecast_minute = FORECAST_ALERT_TIME.split(':')
            forecast_hour = int(forecast_hour)
            forecast_minute = int(forecast_minute)
        except Exception:
            forecast_hour, forecast_minute = 10, 0

        scheduler = BackgroundScheduler(timezone=TZ)

        def _scheduled_trigger():
            """Wrapper to call the daily reminder inside app context."""
            with app.app_context():
                try:
                    logger.info('Scheduled reminder job triggered at %s', now().isoformat())
                    daily_reminder()
                except Exception as exc:  # defensive
                    logger.exception('Scheduled reminder job failed: %s', exc)

        def _scheduled_weekly_digest():
            """Send the weekly digest from the scheduler."""
            with app.app_context():
                try:
                    logger.info('Scheduled weekly digest triggered at %s', now().isoformat())
                    result = _dispatch_weekly_digest(days=7)
                    logger.info(
                        'Weekly digest dispatched (sent=%s skipped=%s)',
                        result.get('sent'),
                        result.get('skipped'),
                    )
                except Exception as exc:  # defensive
                    logger.exception('Scheduled weekly digest job failed: %s', exc)

        def _scheduled_forecast_alerts():
            """Send forecast-based alerts from the scheduler."""
            with app.app_context():
                try:
                    logger.info('Scheduled forecast alerts triggered at %s', now().isoformat())
                    result = _dispatch_forecast_alerts(window=FORECAST_WINDOW_DAYS)
                    logger.info(
                        'Forecast alerts sent (notified=%s skipped=%s)',
                        result.get('notified'),
                        result.get('skipped'),
                    )
                except Exception as exc:  # defensive
                    logger.exception('Scheduled forecast alert job failed: %s', exc)

        logger.info('Scheduling daily reminders at %02d:%02d %s', hour, minute, TIMEZONE)
        scheduler.add_job(_scheduled_trigger, 'cron', hour=hour, minute=minute)

        logger.info(
            'Scheduling weekly digest every %s at %02d:%02d %s',
            WEEKLY_DIGEST_DAY,
            weekly_hour,
            weekly_minute,
            TIMEZONE,
        )
        scheduler.add_job(
            _scheduled_weekly_digest,
            'cron',
            day_of_week=WEEKLY_DIGEST_DAY,
            hour=weekly_hour,
            minute=weekly_minute,
        )

        logger.info(
            'Scheduling forecast alerts at %02d:%02d %s (threshold <= %.1f days)',
            forecast_hour,
            forecast_minute,
            TIMEZONE,
            FORECAST_ALERT_DAYS_THRESHOLD,
        )
        scheduler.add_job(
            _scheduled_forecast_alerts,
            'cron',
            hour=forecast_hour,
            minute=forecast_minute,
        )

        scheduler.start()
        logger.info('Internal scheduler started')
    else:
        logger.info('Internal scheduler disabled by configuration.')

    port = int(os.getenv('PORT', 8000))
    app.run(host='0.0.0.0', port=port)
