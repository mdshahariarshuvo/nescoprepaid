# Heroku Addons Guide for Student Plan

With your Heroku Student Pack ($13/month credits), here's what you should get for this NESCO bot project:

## 🎯 Required Addons (Must Have)

### 1. PostgreSQL Database ⭐ **ESSENTIAL**

**Why:** Your app stores users, meters, and balance history in PostgreSQL.

**Recommended Tier:** `heroku-postgresql:essential-0` (FREE tier)

```bash
heroku addons:create heroku-postgresql:essential-0
```

**Cost:** FREE (included in student plan)
- 10,000 rows limit (plenty for a bot project)
- 1GB storage
- Automatic backups

**Alternative if you need more:**
- `essential-1`: $5/month (20,000 rows, 1GB)
- Only upgrade if you hit the 10,000 row limit

---

## ✅ Recommended Addons (Highly Recommended)

### 2. Heroku Scheduler ⭐ **RECOMMENDED**

**Why:** For reliable daily reminders. Your app has an internal scheduler, but Heroku Scheduler is more reliable for production.

**Tier:** `scheduler:standard` (FREE tier)

```bash
heroku addons:create scheduler:standard
heroku addons:open scheduler
```

**Cost:** FREE
- Run scheduled jobs daily
- More reliable than internal scheduler
- Set it to call `/api/daily-reminder` daily

**Setup:**
1. After adding, open the scheduler dashboard
2. Add a new job:
   - **Command:** `curl https://your-app.herokuapp.com/api/daily-reminder`
   - **Frequency:** Daily at your preferred time (e.g., 11:00 AM)
   - **Timezone:** Your timezone

**Note:** You can disable the internal scheduler by setting `ENABLE_INTERNAL_SCHEDULER=false` if you use this.

---

## 💰 Dyno Costs (What You're Already Using)

Your app needs **2 dynos**:

1. **Web dyno** - Runs Flask API (`gunicorn app:app`)
2. **Worker dyno** - Runs Telegram bot (`python bot.py`)

**Cost with Student Plan:**
- **Free tier:** 550 free dyno hours/month (shared across all apps)
- **If you exceed:** $5/month per dyno

**Calculation:**
- 2 dynos × 730 hours/month = 1,460 hours needed
- You have 550 free hours
- **You'll need to pay for ~910 hours** = ~$6.25/month

**Ways to reduce costs:**
1. Use **Eco dynos** ($5/month per dyno, but sleep after 30 min inactivity)
2. Combine into one dyno (not recommended - bot needs to run continuously)
3. Use **Free tier** and accept that dynos sleep after 30 min inactivity

**Recommendation:** Start with **Eco dynos** for both:
```bash
heroku ps:scale web=1:eco worker=1:eco
```

**Cost:** $10/month for both dynos (within your $13 credit!)

---

## 📊 Optional Addons (Nice to Have)

### 3. Papertrail (Log Management) - FREE

**Why:** Better log viewing and search capabilities.

```bash
heroku addons:create papertrail:choklad
```

**Cost:** FREE
- 16MB/day log retention
- Search and filter logs
- Email alerts for errors

---

### 4. Heroku Metrics (Monitoring) - FREE

**Why:** Monitor your app's performance, response times, and dyno usage.

**Cost:** FREE (built-in, no addon needed)
- View in Heroku dashboard
- Monitor CPU, memory, response times

---

## 🚫 Addons You DON'T Need

❌ **Redis** - Not used in this project
❌ **Memcached** - Not used
❌ **SendGrid/Mailgun** - Not needed (using Telegram for notifications)
❌ **New Relic** - Free tier available, but not essential
❌ **Sentry** - Error tracking (optional, but not required)

---

## 💵 Total Monthly Cost Breakdown

### Minimum Setup (Recommended):
- ✅ PostgreSQL Essential-0: **FREE**
- ✅ Scheduler Standard: **FREE**
- ✅ 2x Eco Dynos: **$10/month**
- ✅ Papertrail: **FREE**

**Total: $10/month** (within your $13 student credit! 🎉)

### Alternative (Free Tier):
- ✅ PostgreSQL Essential-0: **FREE**
- ✅ Scheduler Standard: **FREE**
- ✅ 2x Free Dynos: **FREE** (but sleep after 30 min)
- ✅ Papertrail: **FREE**

**Total: $0/month** (but bot may not respond immediately if dynos are sleeping)

---

## 📝 Step-by-Step Setup

### 1. Add PostgreSQL
```bash
heroku addons:create heroku-postgresql:essential-0
```

### 2. Add Scheduler
```bash
heroku addons:create scheduler:standard
heroku addons:open scheduler
```

### 3. Add Papertrail (Optional)
```bash
heroku addons:create papertrail:choklad
```

### 4. Scale Dynos (Choose one):

**Option A: Eco Dynos (Recommended - $10/month)**
```bash
heroku ps:scale web=1:eco worker=1:eco
```

**Option B: Free Dynos (Free, but may sleep)**
```bash
heroku ps:scale web=1 worker=1
```

### 5. Configure Scheduler
1. Go to Heroku dashboard → Your app → Scheduler
2. Click "Create job"
3. Set:
   - **Command:** `curl https://your-app-name.herokuapp.com/api/daily-reminder`
   - **Frequency:** Daily at 11:00 AM (or your preferred time)
   - **Timezone:** Your timezone

---

## 🎯 My Recommendation for You

**Start with this setup:**

```bash
# 1. PostgreSQL (FREE)
heroku addons:create heroku-postgresql:essential-0

# 2. Scheduler (FREE)
heroku addons:create scheduler:standard

# 3. Papertrail for logs (FREE)
heroku addons:create papertrail:choklad

# 4. Scale with Eco dynos ($10/month total)
heroku ps:scale web=1:eco worker=1:eco
```

**Total Cost: $10/month** ✅ (Well within your $13 credit!)

**Why Eco dynos?**
- More reliable than free tier (don't sleep as aggressively)
- Still affordable
- Better for a production bot that needs to respond quickly

---

## 🔍 Check Your Current Usage

```bash
# View all addons
heroku addons

# View dyno usage
heroku ps

# Check your credit balance
# (View in Heroku dashboard → Account Settings)
```

---

## 💡 Tips to Stay Within Budget

1. **Monitor dyno hours:** Check usage in Heroku dashboard
2. **Use Eco dynos:** Best balance of cost and reliability
3. **Optimize worker:** Make sure bot.py doesn't consume unnecessary resources
4. **Use free addons:** PostgreSQL Essential-0, Scheduler, Papertrail are all free
5. **Monitor database size:** Essential-0 has 10,000 row limit

---

## 🚨 If You Exceed Credits

If you need more:
- **Upgrade dynos:** $5/month per standard dyno
- **Upgrade database:** Essential-1 is $5/month
- **Consider alternatives:** Railway, Render offer free tiers

---

## ✅ Quick Command Reference

```bash
# View all addons
heroku addons

# Remove an addon (if needed)
heroku addons:destroy addon-name

# View addon info
heroku addons:info addon-name

# Open addon dashboard
heroku addons:open addon-name

# Check costs
heroku billing:info
```

---

**Summary:** With $13/month student credits, you can comfortably run this bot with PostgreSQL, Scheduler, and 2 Eco dynos for $10/month, leaving $3 for any extras! 🎉

