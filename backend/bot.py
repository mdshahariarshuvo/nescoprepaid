import os
import logging
import requests
import asyncio
from datetime import datetime, timedelta
from typing import Optional, List, Dict, Any, Tuple, Set
from pathlib import Path
from telegram import Update, ReplyKeyboardMarkup, ReplyKeyboardRemove
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    filters,
    ContextTypes,
    ConversationHandler,
)
from dotenv import load_dotenv

from ai_agent import ai_enabled, interpret_message

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR.parent / ".env", override=False)
load_dotenv(BASE_DIR / ".env", override=False)

# Configuration
TELEGRAM_BOT_TOKEN = os.getenv('TELEGRAM_BOT_TOKEN')
BACKEND_URL = os.getenv('BACKEND_URL', 'http://localhost:8000')
AI_AGENT_ACTIVE = ai_enabled()

# Conversation states
ADD_METER_NUMBER, ADD_METER_NAME, SET_MIN_METER, SET_MIN_AMOUNT = range(4)

# Setup logging
logging.basicConfig(format='%(asctime)s - %(name)s - %(levelname)s - %(message)s', level=logging.INFO)
logger = logging.getLogger(__name__)

def format_report_timestamp(raw: Optional[str]) -> str:
    if not raw:
        return ""
    try:
        # fromisoformat handles YYYY-MM-DDTHH:MM:SS.sss
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return parsed.strftime("%Y-%m-%d   T    %H:%M:%S")
    except ValueError:
        return raw


def _safe_float(value: Any) -> Optional[float]:
    if value is None:
        return None
    text = str(value).strip().replace(',', '')
    if not text:
        return None
    try:
        return float(text)
    except (TypeError, ValueError):
        return None


def _parse_history_timestamp(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    value = str(value).strip()
    if not value:
        return None

    formats = (
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%Y-%m-%d %I:%M:%S %p",
        "%Y-%m-%d %I:%M %p",
        "%d-%m-%Y %H:%M:%S",
        "%d-%m-%Y %H:%M",
        "%d-%b-%Y %H:%M:%S",
        "%d-%b-%Y %H:%M",
    )

    for fmt in formats:
        try:
            return datetime.strptime(value, fmt)
        except ValueError:
            continue

    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _fetch_recharge_history_entries(user_id: int, limit_per_meter: int = 3) -> Dict[str, Any]:
    meter_response = _get_user_meters(user_id)
    if not meter_response.get('success') or not meter_response.get('meters'):
        error_message = meter_response.get('error') or 'No meters found. Add one with /add'
        return {'success': False, 'error': error_message}

    entries: List[Dict[str, Any]] = []
    for meter in meter_response['meters']:
        history = call_backend('/api/meter/recharge-history', {
            'telegram_user_id': user_id,
            'meter_id': meter['id'],
        })

        rows = (history.get('rows') or [])[:limit_per_meter]
        entries.append({
            'meter': meter,
            'success': history.get('success'),
            'rows': rows,
            'error': history.get('error'),
        })

    return {'success': True, 'entries': entries}


def _render_recharge_history_sections(entries: List[Dict[str, Any]], only_numbers: Optional[Set[str]] = None) -> str:
    sections: List[str] = []

    for entry in entries:
        meter = entry.get('meter') or {}
        number = meter.get('number')
        number_str = str(number) if number is not None else None
        if only_numbers and (not number_str or number_str not in only_numbers):
            continue

        header_number = number_str or number or '—'
        header = f"Recharge history for {meter.get('name')} ({header_number}):"
        if not entry.get('success'):
            sections.append(f"{header}\n  ❌ {entry.get('error', 'Unable to fetch history.')}")
            continue

        rows = entry.get('rows') or []
        if not rows:
            sections.append(f"{header}\n  No recharge activity found.")
            continue

        lines = [header]
        for row in rows:
            try:
                rid, token, power, amount, via, date_str, status = row
            except ValueError:
                lines.append(f"  • {' | '.join(row)}")
                continue
            lines.append(
                f"  • {date_str}: {amount} ({power}) via {via} [Token {token}] — {status}"
            )
        sections.append('\n'.join(lines))

    return '\n\n'.join(sections).strip()


def _calculate_recent_recharge_totals(
    entries: List[Dict[str, Any]],
    only_numbers: Optional[Set[str]] = None,
    cutoff_hours: int = 36,
) -> Dict[str, float]:
    cutoff = datetime.now() - timedelta(hours=cutoff_hours)
    totals: Dict[str, float] = {}

    for entry in entries:
        meter = entry.get('meter') or {}
        number = meter.get('number')
        number_str = str(number) if number is not None else None
        if only_numbers and (not number_str or number_str not in only_numbers):
            continue
        if not entry.get('success'):
            continue

        rows = entry.get('rows') or []
        running = 0.0
        included_any = False
        for row in rows:
            amount = None
            if len(row) >= 4:
                amount = _safe_float(row[3])
            if amount is None:
                continue

            timestamp = None
            if len(row) >= 6:
                timestamp = _parse_history_timestamp(row[5])

            if timestamp and timestamp < cutoff:
                continue

            running += amount
            included_any = True

        if running == 0.0 and not included_any and rows:
            fallback_amount = _safe_float(rows[0][3]) if len(rows[0]) >= 4 else None
            if fallback_amount:
                running = fallback_amount

        if running > 0.0 and number_str:
            totals[number_str] = running

    return totals


def build_daily_usage_summary(report: Dict[str, Any]) -> Dict[str, Any]:
    start_str = report.get('start_date')
    end_str = report.get('end_date')
    if not start_str or not end_str:
        return {'rows': [], 'meter_totals': {}, 'period': None, 'total_usage': 0.0, 'meter_forecasts': {}}

    try:
        start_date = datetime.fromisoformat(start_str).date()
        end_date = datetime.fromisoformat(end_str).date()
    except ValueError:
        return {'rows': [], 'meter_totals': {}, 'period': None, 'total_usage': 0.0, 'meter_forecasts': {}}

    if end_date < start_date:
        start_date, end_date = end_date, start_date

    day_usage: Dict[str, float] = {}
    meter_totals: Dict[str, float] = {}
    meter_forecasts: Dict[str, Dict[str, Any]] = {}

    for meter_entry in report.get('meters', []):
        meter_info = meter_entry.get('meter') or {}
        label = meter_info.get('name') or meter_info.get('number') or 'Meter'
        series = meter_entry.get('series') or []
        try:
            series_sorted = sorted(
                (item for item in series if item.get('date')),
                key=lambda item: item['date'],
            )
        except KeyError:
            series_sorted = series

        prev_balance: Optional[float] = None
        prev_date: Optional[datetime] = None

        for entry in series_sorted:
            date_str = entry.get('date')
            if not date_str:
                continue
            try:
                current_date = datetime.fromisoformat(date_str).date()
            except ValueError:
                continue

            balance = entry.get('balance')
            if balance is None:
                prev_balance = None
                prev_date = None
                continue

            try:
                bal_value = float(balance)
            except (TypeError, ValueError):
                prev_balance = None
                prev_date = None
                continue

            if prev_balance is not None and prev_date is not None:
                usage = prev_balance - bal_value
                if usage > 0:
                    # Attribute usage to the previous day (when the electricity was consumed)
                    day_key = prev_date.isoformat()
                    day_usage[day_key] = day_usage.get(day_key, 0.0) + usage
                    meter_totals[label] = meter_totals.get(label, 0.0) + usage

            prev_balance = bal_value
            prev_date = current_date

        forecast_info = meter_entry.get('forecast')
        if forecast_info:
            meter_forecasts[label] = forecast_info

    rows: List[Dict[str, Any]] = []
    current = start_date
    total_usage = 0.0
    while current <= end_date:
        date_key = current.isoformat()
        usage_val = float(day_usage.get(date_key, 0.0))
        total_usage += usage_val
        rows.append({'date': date_key, 'usage': usage_val})
        current += timedelta(days=1)

    period_label = f"{start_date.strftime('%d %b %Y')} → {end_date.strftime('%d %b %Y')}"
    return {
        'rows': rows,
        'meter_totals': meter_totals,
        'period': period_label,
        'total_usage': total_usage,
        'meter_forecasts': meter_forecasts,
    }


# Helper function to call backend
def call_backend(endpoint, data=None, method='POST'):
    try:
        url = f"{BACKEND_URL}{endpoint}"
        logger.info('Calling backend %s %s', method, url)
        if method == 'POST':
            response = requests.post(url, json=data, timeout=30)
        else:
            response = requests.get(url, params=data, timeout=30)
        logger.info('Backend responded %s for %s', response.status_code, url)
        try:
            return response.json()
        except Exception as exc:
            logger.exception('Failed to decode JSON from backend %s: %s', url, exc)
            return {'success': False, 'error': 'Invalid JSON from backend'}
    except Exception as e:
        logger.exception('Backend call failed: %s', e)
        return {'success': False, 'error': str(e)}

# Command handlers
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    result = call_backend('/webhook/telegram', {
        'command': 'start',
        'telegram_user_id': user_id
    })
    
    await update.message.reply_text(result.get('message', 'Welcome to NESCO Meter Bot!'))

async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    help_text = """
📋 *Available Commands:*

/add - Add a meter
/list - List your meters
/check - Check all balances
/info - Customer info from NESCO
/history - Recharge history
/consumption - Monthly usage summary
/remove - Remove a meter
/report - Daily uses report (last 28 days)
/daysleft - Estimate days remaining
/minbalance - Set minimum balance alert
/reminder - Toggle daily reminder
/help - Show this help message

💡 *Tips:*
1. Start by adding your meter with /add
2. Use /check for instant balance updates
3. Stay informed with the 28-day /report view
4. Turn on reminders with /reminder
"""
    await update.message.reply_text(help_text, parse_mode='Markdown')

# Add meter conversation
async def add_meter_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "📝 Let's add a new meter!\n\n"
        "Please send your user ID (e.g., 12047467).\n"
        "Send /cancel to abort."
    )
    return ADD_METER_NUMBER

async def add_meter_number(update: Update, context: ContextTypes.DEFAULT_TYPE):
    meter_number = update.message.text.strip()
    
    if not meter_number.isdigit():
        await update.message.reply_text("❌ Please send a valid numeric ID.")
        return ADD_METER_NUMBER
    
    context.user_data['meter_number'] = meter_number
    await update.message.reply_text("Great! Now send a name for this meter (e.g., Home, Shop, Office)")
    return ADD_METER_NAME

async def add_meter_name(update: Update, context: ContextTypes.DEFAULT_TYPE):
    meter_name = update.message.text.strip()
    meter_number = context.user_data['meter_number']
    user_id = update.effective_user.id
    
    await update.message.reply_text("⏳ Adding meter and verifying with NESCO...")
    
    result = call_backend('/api/add-meter', {
        'telegram_user_id': user_id,
        'meter_number': meter_number,
        'meter_name': meter_name
    })
    
    if result.get('success'):
        await update.message.reply_text(result['message'])
        meters_response = _get_user_meters(user_id)
        owner_name: Optional[str] = None
        if meters_response.get('success'):
            meters = meters_response.get('meters', [])
            new_meter = next((m for m in meters if str(m.get('number')) == str(meter_number)), None)
            if new_meter:
                detail = call_backend('/api/meter/customer-info', {
                    'telegram_user_id': user_id,
                    'meter_id': new_meter.get('id'),
                })
                summary = detail.get('summary') if isinstance(detail, dict) else None
                owner_name_raw = (summary or {}).get('name')
                if owner_name_raw:
                    owner_name = owner_name_raw.strip()
        if owner_name:
            await update.message.reply_text(f"Welcome To Nesco Bot / {owner_name}")
    else:
        await update.message.reply_text(f"❌ Error: {result.get('error', 'Unknown error')}")
    
    context.user_data.clear()
    return ConversationHandler.END

async def list_meters(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    result = call_backend('/api/list-meters', {'telegram_user_id': user_id})
    
    if not result.get('success'):
        await update.message.reply_text(f"❌ Error: {result.get('error')}")
        return
    
    meters = result.get('meters', [])
    if not meters:
        await update.message.reply_text(result.get('message', 'No meters found'))
        return
    
    message = "📊 *Your Meters:*\n\n"
    for i, meter in enumerate(meters, 1):
        message += f"{i}. *{meter['name']}*\n"
        message += f"   Number: `{meter['number']}`\n"
        last_balance = meter.get('last_balance')
        min_balance = meter.get('min_balance')
        if last_balance is not None:
            message += f"   Last Balance: {last_balance} BDT\n"
            try:
                if min_balance is not None and float(last_balance) < float(min_balance):
                    message += f"   Minimum Threshold: {min_balance} BDT\n"
            except (TypeError, ValueError):
                pass
        message += "\n"
    
    await update.message.reply_text(message, parse_mode='Markdown')

async def check_balances(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    chat_id = update.effective_chat.id

    # First: try to fetch a fast DB-only cached snapshot and send it immediately.
    loop = asyncio.get_running_loop()
    try:
        cached = await loop.run_in_executor(None, call_backend, '/api/check-balances-cached', {'telegram_user_id': user_id})
    except Exception as exc:
        logger.exception('Cached call failed: %s', exc)
        cached = None

    if cached and cached.get('success') and cached.get('results'):
        results = cached.get('results', [])
        header_ts = cached.get('timestamp') or ''
        snapshot_lines = []
        snapshot_lines.append('🔎 Quick (cached) balances:')
        if header_ts:
            snapshot_lines.append(f'Last snapshot: {format_report_timestamp(header_ts)}')

        for r in results[:6]:
            if r.get('error'):
                snapshot_lines.append(f"• {r.get('name')} ({r.get('number')}): ❌ {r.get('error')}")
                continue
            bal = r.get('balance')
            try:
                bal_text = f"{float(bal):.2f} BDT"
            except Exception:
                bal_text = str(bal)
            emoji = '⚠️' if r.get('alert') else '✅'
            snapshot_lines.append(f"• {emoji} {r.get('name')}: {bal_text}")
            forecast = r.get('forecast') or {}
            days_left = _safe_float(forecast.get('days_left')) if isinstance(forecast, dict) else None
            if days_left is not None and days_left > 0:
                snapshot_lines[-1] += f" (~{days_left:.1f} days left)"

        snapshot_text = '\n'.join(snapshot_lines)
        try:
            await context.bot.send_message(chat_id=chat_id, text=snapshot_text)
        except Exception:
            logger.exception('Failed to send cached snapshot to %s', chat_id)
    else:
        # no cached snapshot available; send a short acknowledgement so the user sees activity
        try:
            await update.message.reply_text("⏳ Checking balances... I'll send the full result here shortly.")
        except Exception:
            logger.exception('Failed to send ack to %s', chat_id)

    # Schedule the long-running backend call in background so we don't block the handler
    async def _bg_check_and_send(user_id: int, chat_id: int, language: str = 'bn'):
        loop = asyncio.get_running_loop()
        try:
            if AI_AGENT_ACTIVE:
                result = await loop.run_in_executor(None, call_backend, '/api/check-balances-nlp', {'telegram_user_id': user_id, 'language': language})
                # send NLP reply first if available
                # We no longer auto-send the NLP-generated free-form reply here because
                # it often contains short sentences that duplicate or confuse the structured
                # balance report. The structured `results` will be used to build the reply below.
                if result and result.get('results'):
                    results = result.get('results')
                    timestamp = result.get('timestamp')
                else:
                    result = await loop.run_in_executor(None, call_backend, '/api/check-balances', {'telegram_user_id': user_id})
                    timestamp = result.get('timestamp')
                    results = result.get('results', [])
            else:
                result = await loop.run_in_executor(None, call_backend, '/api/check-balances', {'telegram_user_id': user_id})
                results = result.get('results', [])
                timestamp = result.get('timestamp')

            if not result.get('success'):
                await context.bot.send_message(chat_id=chat_id, text=f"❌ Error: {result.get('error')}")
                return

            # Detect if any meters increased balance (likely recharge)
            recharged_numbers: Set[str] = set()
            for meter in results:
                number = meter.get('number')
                recharge_val = _safe_float(meter.get('recharge_since_yesterday'))
                if number and recharge_val is not None and recharge_val > 0:
                    recharged_numbers.add(str(number))

            history_entries: List[Dict[str, Any]] = []
            history_append = ''
            recharge_totals: Dict[str, float] = {}

            if recharged_numbers:
                try:
                    history_result = await loop.run_in_executor(
                        None,
                        _fetch_recharge_history_entries,
                        user_id,
                        5,
                    )
                except Exception as history_exc:  # noqa: BLE001
                    logger.exception('Failed to fetch recharge history for user %s: %s', user_id, history_exc)
                    history_result = {'success': False, 'error': 'Unable to fetch recharge history.'}

                if history_result.get('success'):
                    history_entries = history_result.get('entries', [])
                    recharge_totals = _calculate_recent_recharge_totals(history_entries, recharged_numbers)
                    history_append = _render_recharge_history_sections(history_entries, recharged_numbers)
                else:
                    history_append = history_result.get('error', '') or ''

            # build human-friendly message
            header_timestamp = format_report_timestamp(timestamp) if timestamp else result.get('timestamp', '')
            total_usage_all = 0.0
            usage_available = False
            for meter in results:
                if meter.get('error'):
                    continue
                usage_val = _safe_float(meter.get('usage_since_yesterday'))
                if usage_val is not None:
                    usage_available = True
                    total_usage_all += max(usage_val, 0.0)

            message = "💰 *Balance Report*\n"
            header_lines: List[str] = []
            if header_timestamp:
                header_lines.append(f"_{header_timestamp}_")
            
            # Add Last Update line - fixed to midnight since NESCO records balance at 12:00 AM
            try:
                if timestamp:
                    ts_obj = datetime.fromisoformat(str(timestamp))
                    # Get today's date and set time to midnight
                    today_date = ts_obj.strftime('%d %B %Y')
                    header_lines.append(f"Last Update: {today_date} 12:00:00 AM")
            except Exception:
                pass

            if usage_available:
                header_lines.append(f"Total used since yesterday: {total_usage_all:.2f} BDT")

            if header_lines:
                message += '\n'.join(header_lines) + "\n\n"
            else:
                message += "\n"

            for i, meter in enumerate(results, 1):
                if 'error' in meter:
                    message += f"{i}. *{meter['name']}* ({meter['number']})\n"
                    message += f"   ❌ Error: {meter['error']}\n\n"
                else:
                    alert_emoji = "⚠️" if meter.get('alert') else "✅"
                    message += f"{i}. {alert_emoji} *{meter['name']}* ({meter['number']})\n"
                    balance_val = _safe_float(meter.get('balance'))
                    raw_balance = meter.get('balance')
                    balance_display = (
                        f"{balance_val:.2f}"
                        if balance_val is not None
                        else (str(raw_balance) if raw_balance is not None else "Unknown")
                    )

                    yesterday_balance = _safe_float(meter.get('yesterday_balance'))
                    delta_val = _safe_float(meter.get('delta'))

                    meter_number = str(meter.get('number')) if meter.get('number') is not None else None
                    recharge_total = _safe_float(meter.get('recharge_since_yesterday'))
                    if recharge_total is None and meter_number:
                        recharge_total = recharge_totals.get(meter_number)

                    usage_amount = _safe_float(meter.get('usage_since_yesterday'))

                    if yesterday_balance is not None:
                        message += f"   Yesterday: {yesterday_balance:.2f} BDT\n"
                    else:
                        message += "   Yesterday: Not available yet\n"

                    if usage_amount is not None:
                        message += f"   Used since yesterday: {max(usage_amount, 0.0):.2f} BDT\n"

                    if recharge_total is not None and recharge_total > 0.005:
                        message += f"   Recharged: {recharge_total:.2f} BDT\n"

                    net_change = None
                    if balance_val is not None and yesterday_balance is not None:
                        net_change = balance_val - yesterday_balance
                    elif delta_val is not None:
                        net_change = delta_val

                    pct_value = None
                    change_text = ''
                    baseline_for_pct = yesterday_balance if yesterday_balance not in (None, 0.0) else None
                    tolerance = 0.005
                    if net_change is not None and abs(net_change) > tolerance:
                        if baseline_for_pct:
                            try:
                                pct_value = (net_change / baseline_for_pct) * 100.0
                            except Exception:
                                pct_value = None
                        arrow = '↑' if net_change > tolerance else '↓'
                        pct_text = f" ({pct_value:+.2f}%)" if pct_value is not None else ''
                        change_text = f" ({arrow}{abs(net_change):.2f} BDT since yesterday{pct_text})"

                    message += f"   Current: *{balance_display} BDT*{change_text}\n"

                    if meter.get('alert'):
                        message += f"   🚨 Below minimum ({meter['min_balance']} BDT)!\n"

                    forecast = meter.get('forecast') or {}
                    avg_daily = _safe_float(forecast.get('average_daily_usage')) if isinstance(forecast, dict) else None
                    days_left = _safe_float(forecast.get('days_left')) if isinstance(forecast, dict) else None
                    eta_label = None
                    if isinstance(forecast, dict):
                        eta_label = forecast.get('cutoff_display') or forecast.get('eta_display')

                    if days_left is not None and days_left > 0:
                        avg_text = f"{(avg_daily or 0.0):.2f}" if avg_daily is not None else "?"
                        message += f"   Forecast: ~{days_left:.1f} days left (avg {avg_text} BDT/day; est. {eta_label or 'soon'})\n"
                    elif isinstance(forecast, dict) and forecast:
                        message += "   Forecast: Not enough recent usage to estimate days left\n"

                    message += "\n"

            if history_append:
                message = message.rstrip() + "\n\n" + history_append

            await context.bot.send_message(chat_id=chat_id, text=message, parse_mode='Markdown')
        except Exception as exc:
            logger.exception('Background check failed for %s: %s', user_id, exc)
            try:
                await context.bot.send_message(chat_id=chat_id, text='❌ Failed to fetch balances. Please try again later.')
            except Exception:
                pass

    # fire-and-forget
    asyncio.create_task(_bg_check_and_send(user_id, chat_id, 'bn'))

async def usage_report(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    await update.message.reply_text("📈 Fetching your last 28 days of usage...")

    result = call_backend('/api/v2/daily-balance-report', {
        'telegram_user_id': user_id,
        'days': 28,
    })

    if not result.get('success'):
        await update.message.reply_text(f"❌ Error: {result.get('error', 'Unable to generate report')}")
        return

    summary = build_daily_usage_summary(result)
    rows = summary.get('rows', [])
    if not rows:
        await update.message.reply_text("Daily usage data is not available yet. Try running /check first.")
        return

    table_lines = ["Date         Used (BDT)", "-----------------------"]
    for row in rows:
        date = row.get('date', '—')
        usage = float(row.get('usage') or 0.0)
        try:
            date_label = datetime.fromisoformat(date).strftime('%d %b')
        except ValueError:
            date_label = date
        table_lines.append(f"{date_label:<6}      {usage:>7.2f}")

    total_usage = float(summary.get('total_usage') or 0.0)
    period = summary.get('period')
    meter_totals = summary.get('meter_totals') or {}
    top_meters: List[Tuple[str, float]] = sorted(
        ((name, float(amount)) for name, amount in meter_totals.items() if amount > 0),
        key=lambda item: item[1],
        reverse=True,
    )[:3]

    message_lines = ["🧾 *Daily Usage Report (Last 28 Days)*"]
    if period:
        message_lines.append(f"_{period}_")
    message_lines.append("")
    message_lines.append("\n".join(table_lines))
    message_lines.append("")

    if total_usage > 0:
        message_lines.append(f"Total used: *{total_usage:.2f} BDT*")
    else:
        message_lines.append("No usage changes detected in this period.")

    if top_meters:
        message_lines.append("")
        message_lines.append("Top usage meters:")
        for name, amount in top_meters:
            message_lines.append(f"• {name}: {amount:.2f} BDT")

    meter_forecasts = summary.get('meter_forecasts') or {}
    if meter_forecasts:
        message_lines.append("")
        message_lines.append("Forecasts:")
        for label, forecast in meter_forecasts.items():
            message_lines.append(f"• {label}")
            sparkline = forecast.get('sparkline')
            if sparkline:
                message_lines.append(f"  Usage: {sparkline}")
            avg_usage = _safe_float(forecast.get('average_daily_usage')) or 0.0
            if avg_usage > 0:
                message_lines.append(f"  Avg: {avg_usage:.2f} BDT/day")
            days_left = _safe_float(forecast.get('days_left'))
            if days_left is not None:
                eta_label = forecast.get('cutoff_display') or forecast.get('eta_display')
                message_lines.append(
                    f"  Days left: {days_left:.1f} (est. {eta_label or 'soon'})"
                )
            else:
                message_lines.append("  Days left: No recent usage")

    try:
        await update.message.reply_text("\n".join(message_lines), parse_mode='Markdown')
    except Exception:
        logger.exception('Failed to send usage report for user %s', user_id)
        await update.message.reply_text("Report generated, but I couldn't format it for Telegram. I'll send a plain-text version:")
        await update.message.reply_text("\n".join(message_lines))


async def days_left(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    await update.message.reply_text("⏳ Calculating how long your balances may last...")

    result = call_backend('/api/check-balances-cached', {'telegram_user_id': user_id})
    if not result.get('success'):
        await update.message.reply_text(f"❌ Error: {result.get('error', 'Unable to read balances')}")
        return

    entries = result.get('results') or []
    if not entries:
        await update.message.reply_text("No meters found. Add one with /add")
        return

    lines: List[str] = ["🧮 *Days Left Estimate*", ""]
    has_forecast = False

    for idx, meter in enumerate(entries, start=1):
        label = f"{meter.get('name')} ({meter.get('number')})"
        balance_val = _safe_float(meter.get('balance'))
        balance_text = f"{balance_val:.2f} BDT" if balance_val is not None else str(meter.get('balance'))

        forecast = meter.get('forecast') if isinstance(meter.get('forecast'), dict) else {}
        usage_samples = forecast.get('usage_samples') or 0
        avg_usage = _safe_float(forecast.get('average_daily_usage')) if forecast else None
        days_remaining = _safe_float(forecast.get('days_left')) if forecast else None
        eta_label = forecast.get('cutoff_display') or forecast.get('eta_display') if forecast else None

        lines.append(f"{idx}. *{label}*")
        lines.append(f"   Current balance: {balance_text}")

        if usage_samples and avg_usage is not None and avg_usage > 0 and days_remaining is not None and days_remaining > 0:
            has_forecast = True
            lines.append(f"   Avg daily usage: {avg_usage:.2f} BDT")
            lines.append(f"   Days left: {days_remaining:.1f} (est. {eta_label or 'soon'})")
        else:
            lines.append("   Not enough recent usage to estimate days left. Run /check again over the next day.")

        lines.append("")

    if not has_forecast:
        lines.append("Tip: The bot needs at least one day of usage data to estimate days left.")

    await update.message.reply_text("\n".join(lines).strip(), parse_mode='Markdown')


def _get_user_meters(telegram_user_id: int) -> Dict[str, Any]:
    response = call_backend('/api/list-meters', {'telegram_user_id': telegram_user_id})
    return response


async def customer_info(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    await update.message.reply_text("📇 Fetching customer info...")

    meter_response = _get_user_meters(user_id)
    if not meter_response.get('success') or not meter_response.get('meters'):
        await update.message.reply_text("No meters found. Add one with /add")
        return

    meters = meter_response['meters']
    sections: List[str] = []

    for meter in meters:
        detail = call_backend('/api/meter/customer-info', {
            'telegram_user_id': user_id,
            'meter_id': meter['id'],
        })

        header = f"Customer info for {meter['name']} ({meter['number']}):"
        if not detail.get('success'):
            sections.append(f"{header}\n  ❌ {detail.get('error', 'Unable to fetch details.')}")
            continue

        summary = detail.get('summary') or {}
        lines = [header]
        if summary:
            if summary.get('name'):
                lines.append(f"  Name: {summary['name']}")
            if summary.get('address'):
                lines.append(f"  Address: {summary['address']}")
            if summary.get('office'):
                lines.append(f"  Office: {summary['office']}")
            if summary.get('feeder'):
                lines.append(f"  Feeder: {summary['feeder']}")
            if summary.get('meter_number') and summary['meter_number'] != meter['number']:
                lines.append(f"  Meter Number: {summary['meter_number']}")
            if summary.get('approved_load_kw'):
                lines.append(f"  Approved Load: {summary['approved_load_kw']} kW")
        else:
            fields = detail.get('fields') or []
            for field in fields[:8]:
                label = field.get('label')
                value = field.get('value')
                if value:
                    lines.append(f"  {label}: {value}")

        sections.append('\n'.join(lines))

    if not sections:
        await update.message.reply_text("Unable to fetch customer info right now. Please try again later.")
        return

    message = '\n\n'.join(sections).strip()
    if not message:
        message = "Customer info is currently unavailable."
    await update.message.reply_text(message)


async def recharge_history(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    await update.message.reply_text("🔄 Fetching recent recharge history...")

    history_result = _fetch_recharge_history_entries(user_id, limit_per_meter=3)
    if not history_result.get('success'):
        await update.message.reply_text(history_result.get('error', 'Unable to fetch recharge history.'))
        return

    message = _render_recharge_history_sections(history_result.get('entries', []))
    if not message:
        await update.message.reply_text("Recharge history is currently unavailable.")
        return

    await update.message.reply_text(message)


async def monthly_consumption(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    await update.message.reply_text("📊 Fetching monthly usage from NESCO...")

    meter_response = _get_user_meters(user_id)
    if not meter_response.get('success') or not meter_response.get('meters'):
        await update.message.reply_text("No meters found. Add one with /add")
        return

    meters = meter_response['meters']
    sections: List[str] = []

    for meter in meters:
        usage = call_backend('/api/meter/monthly-consumption', {
            'telegram_user_id': user_id,
            'meter_id': meter['id'],
        })

        header = f"Monthly consumption for {meter['name']} ({meter['number']}):"
        if not usage.get('success'):
            sections.append(f"{header}\n  ❌ {usage.get('error', 'Unable to fetch usage data.')}")
            continue

        rows = usage.get('rows', [])[:6]
        if not rows:
            sections.append(f"{header}\n  No monthly usage records available.")
            continue

        lines = [header]
        for row in rows:
            try:
                year, month, recharge, discount, used = row
            except ValueError:
                lines.append(f"  • {' | '.join(row)}")
                continue
            month_label = f"{month} {year}".strip()
            lines.append(
                f"  • {month_label}: Usage {used}, Recharge {recharge}, Discount {discount}"
            )
        sections.append('\n'.join(lines))

    if not sections:
        await update.message.reply_text("Unable to fetch monthly usage right now. Please try again later.")
        return

    message = '\n\n'.join(sections).strip()
    if not message:
        message = "Monthly usage data is currently unavailable."
    await update.message.reply_text(message)

async def remove_meter_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    result = call_backend('/api/list-meters', {'telegram_user_id': user_id})
    
    if not result.get('success') or not result.get('meters'):
        await update.message.reply_text("No meters to remove. Add one with /add")
        return
    
    meters = result['meters']
    keyboard = [[f"{i}. {m['name']} ({m['number']})"] for i, m in enumerate(meters, 1)]
    keyboard.append(["Cancel"])
    
    reply_markup = ReplyKeyboardMarkup(keyboard, one_time_keyboard=True, resize_keyboard=True)
    context.user_data['remove_meters'] = meters
    
    await update.message.reply_text(
        "Select a meter to remove:",
        reply_markup=reply_markup
    )

async def remove_meter_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text
    
    if text == "Cancel":
        await update.message.reply_text("Cancelled", reply_markup=ReplyKeyboardRemove())
        return
    
    try:
        index = int(text.split('.')[0]) - 1
        meters = context.user_data.get('remove_meters', [])
        meter = meters[index]
        
        user_id = update.effective_user.id
        result = call_backend('/api/remove-meter', {
            'telegram_user_id': user_id,
            'meter_id': meter['id']
        })
        
        if result.get('success'):
            await update.message.reply_text(result['message'], reply_markup=ReplyKeyboardRemove())
        else:
            await update.message.reply_text(f"❌ Error: {result.get('error')}", reply_markup=ReplyKeyboardRemove())
    except:
        await update.message.reply_text("Invalid selection", reply_markup=ReplyKeyboardRemove())


async def handle_free_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message is None:
        return

    text = update.message.text.strip()
    if not text:
        return

    if context.user_data.get('remove_meters'):
        await remove_meter_confirm(update, context)
        return

    logger.info('Received free-text from %s: %s', update.effective_user.id if update.effective_user else 'unknown', text)

    # Quick heuristic: handle common Bangla (বাংলা) phrases locally to avoid depending on the AI
    text_lower = text.lower()
    bangla_check_triggers = [
        'ব্যালেন্স', 'ব্যালান্স', 'ব্যালেন্স কতো', 'ব্যালেন্স কেমন', 'বাতিল ব্যালেন্স', 'ব্যালেন্সটা',
        'ব্যালেন্স এখন', 'ব্যালান্স কতো', 'বলুন ব্যালেন্স', 'কি ব্যালেন্স', 'এখন ব্যালেন্স'
    ]
    # romanized common phrases
    roman_triggers = ['balance', 'balans', 'balence', 'balans koto']

    for trig in bangla_check_triggers:
        if trig in text_lower:
            logger.info('Bangla trigger matched (%s) for user %s', trig, update.effective_user.id if update.effective_user else 'unknown')
            # direct trigger: call check_balances and return
            await update.message.reply_text("⏳ ব্যালেন্স চেক করা হচ্ছে... অনুগ্রহ করে অপেক্ষা করুন...")
            await check_balances(update, context)
            return

    for trig in roman_triggers:
        if trig in text_lower:
            logger.info('Roman trigger matched (%s) for user %s', trig, update.effective_user.id if update.effective_user else 'unknown')
            await update.message.reply_text("⏳ Checking balances... This may take a moment...")
            await check_balances(update, context)
            return

    if not AI_AGENT_ACTIVE:
        await update.message.reply_text(
            "Please use the available commands. Send /help to see them.")
        return

    user_id = update.effective_user.id
    meter_context = []
    meter_resp = call_backend('/api/list-meters', {'telegram_user_id': user_id})
    if meter_resp.get('success'):
        meter_context = meter_resp.get('meters', [])

    ai_result = interpret_message(text, meter_context)
    if not ai_result:
        await update.message.reply_text(
            "🤖 I didn't catch that. Try using /help for the list of commands.")
        return

    intent = (ai_result.get('intent') or '').upper()
    response_text = ai_result.get('response')
    if response_text:
        await update.message.reply_text(response_text)

    if intent == 'SMALL_TALK':
        if not response_text:
            await update.message.reply_text("হাই! সব কমান্ড দেখতে /help পাঠান।")
        return

    command_hint_intents = {
        'CHECK_BALANCES',
        'LIST_METERS',
        'START',
        'HELP',
        'TOGGLE_REMINDER',
        'USAGE_REPORT',
        'CUSTOMER_INFO',
        'RECHARGE_HISTORY',
        'HISTORY',
        'MONTHLY_CONSUMPTION',
        'MONTHLY_USAGE',
        'ADD_METER',
        'REMOVE_METER',
    }

    if intent in command_hint_intents:
        if not response_text:
            await update.message.reply_text("প্রাসঙ্গিক কমান্ডটি দেখতে /help ব্যবহার করুন।")
        return

    if not response_text:
        await update.message.reply_text("Sorry, I don't understand that yet. Send /help to see available actions.")

# Min balance conversation
async def minbalance_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    result = call_backend('/api/list-meters', {'telegram_user_id': user_id})
    
    if not result.get('success') or not result.get('meters'):
        await update.message.reply_text("No meters found. Add one with /add")
        return ConversationHandler.END
    
    meters = result['meters']
    keyboard = [[f"{i}. {m['name']}"] for i, m in enumerate(meters, 1)]
    keyboard.append(["Cancel"])
    
    reply_markup = ReplyKeyboardMarkup(keyboard, one_time_keyboard=True, resize_keyboard=True)
    context.user_data['minbalance_meters'] = meters
    
    await update.message.reply_text("Select a meter:", reply_markup=reply_markup)
    return SET_MIN_METER

async def minbalance_meter_selected(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text
    
    if text == "Cancel":
        await update.message.reply_text("Cancelled", reply_markup=ReplyKeyboardRemove())
        return ConversationHandler.END
    
    try:
        index = int(text.split('.')[0]) - 1
        meters = context.user_data.get('minbalance_meters', [])
        meter = meters[index]
        
        context.user_data['selected_meter'] = meter
        await update.message.reply_text(
            f"Send minimum balance amount for *{meter['name']}* (in BDT):",
            parse_mode='Markdown',
            reply_markup=ReplyKeyboardRemove()
        )
        return SET_MIN_AMOUNT
    except:
        await update.message.reply_text("Invalid selection", reply_markup=ReplyKeyboardRemove())
        return ConversationHandler.END

async def minbalance_amount(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        amount = float(update.message.text)
        meter = context.user_data['selected_meter']
        user_id = update.effective_user.id
        
        result = call_backend('/api/set-min-balance', {
            'telegram_user_id': user_id,
            'meter_id': meter['id'],
            'min_balance': amount
        })
        
        if result.get('success'):
            await update.message.reply_text(result['message'])
        else:
            await update.message.reply_text(f"❌ Error: {result.get('error')}")
    except ValueError:
        await update.message.reply_text("❌ Please send a valid number")
    
    context.user_data.clear()
    return ConversationHandler.END

async def toggle_reminder(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    result = call_backend('/api/toggle-reminder', {'telegram_user_id': user_id})
    
    if result.get('success'):
        await update.message.reply_text(result['message'])
    else:
        await update.message.reply_text(f"❌ Error: {result.get('error')}")

async def about_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    about_text = (
        "This project is developed by Shahariar Shuvo.\n"
        "To learn more, visit https://shahariarshuvo.me"
    )
    await update.message.reply_text(about_text)

async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("Cancelled", reply_markup=ReplyKeyboardRemove())
    context.user_data.clear()
    return ConversationHandler.END

def main():
    if not TELEGRAM_BOT_TOKEN:
        logger.error("TELEGRAM_BOT_TOKEN not set!")
        return
    
    application = Application.builder().token(TELEGRAM_BOT_TOKEN).build()
    
    # Command handlers
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("help", help_command))
    application.add_handler(CommandHandler("about", about_command))
    application.add_handler(CommandHandler("list", list_meters))
    application.add_handler(CommandHandler("check", check_balances))
    application.add_handler(CommandHandler("info", customer_info))
    application.add_handler(CommandHandler("history", recharge_history))
    application.add_handler(CommandHandler("consumption", monthly_consumption))
    application.add_handler(CommandHandler("reminder", toggle_reminder))
    application.add_handler(CommandHandler("report", usage_report))
    application.add_handler(CommandHandler("daysleft", days_left))
    
    # Add meter conversation
    add_conv = ConversationHandler(
        entry_points=[CommandHandler("add", add_meter_start)],
        states={
            ADD_METER_NUMBER: [MessageHandler(filters.TEXT & ~filters.COMMAND, add_meter_number)],
            ADD_METER_NAME: [MessageHandler(filters.TEXT & ~filters.COMMAND, add_meter_name)],
        },
        fallbacks=[CommandHandler("cancel", cancel)]
    )
    application.add_handler(add_conv)
    
    # Min balance conversation
    minbalance_conv = ConversationHandler(
        entry_points=[CommandHandler("minbalance", minbalance_start)],
        states={
            SET_MIN_METER: [MessageHandler(filters.TEXT & ~filters.COMMAND, minbalance_meter_selected)],
            SET_MIN_AMOUNT: [MessageHandler(filters.TEXT & ~filters.COMMAND, minbalance_amount)],
        },
        fallbacks=[CommandHandler("cancel", cancel)]
    )
    application.add_handler(minbalance_conv)
    
    # Remove meter (simplified, can be conversation if needed)
    application.add_handler(CommandHandler("remove", remove_meter_start))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_free_text))
    
    logger.info("Bot started successfully!")
    application.run_polling(allowed_updates=Update.ALL_TYPES)

if __name__ == '__main__':
    main()
