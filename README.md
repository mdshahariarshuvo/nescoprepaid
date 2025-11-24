# NESCO Prepaid Meter Assistant (Version 1.0)

A Telegram bot and web application for monitoring NESCO (Nigeria Electricity Supply Corporation) prepaid meter balances.

> [!IMPORTANT]
> **Version 1.0 Release**: This is the first stable release of the NESCO Prepaid Meter Monitor.

## 🌟 Features

- 📊 **Multi-Meter Monitoring**: Track multiple prepaid meters from a single dashboard.
- 🤖 **Telegram Bot**: Full control and monitoring via a user-friendly Telegram bot.
- 📱 **Daily Reminders**: Get automatic balance updates every day at 11 AM.
- ⚠️ **Low Balance Alerts**: Receive instant notifications when your balance drops below your set threshold.
- 📈 **Usage History**: View detailed usage history and reports.
- 🌐 **Web Dashboard**: A modern React-based web interface for managing your account.
- 🛡️ **Admin Dashboard**: Dedicated admin panel for user and system management.
- 🧠 **AI Agent Integration**: (Optional) Natural language processing for advanced user interactions.

## ⚙️ Configuration (.env Setup)

To run this project, you must configure the environment variables.

1.  Navigate to the `backend` directory:
    ```bash
    cd backend
    ```
2.  Create a `.env` file by copying the example:
    ```bash
    cp .env.example .env
    ```
3.  Open `.env` and fill in the required values:
    -   `TELEGRAM_BOT_TOKEN`: Get this from [@BotFather](https://t.me/BotFather).
    -   `BACKEND_URL`: `http://localhost:8000` for local development.
    -   `DATABASE_URL`: Your PostgreSQL connection string (e.g., `postgresql://localhost/nesco_bot`).
    -   (Optional) `AI_AGENT_ENABLED`: Set to `true` to enable AI features.

## 🚀 How to Run Locally

### Prerequisites
-   Python 3.11+
-   Node.js & npm
-   PostgreSQL

### 1. Backend Setup
Open a terminal and run:
```bash
cd backend
# Create virtual environment (optional but recommended)
python -m venv venv
source venv/bin/activate  # On Windows: venv\Scripts\activate

# Install dependencies
pip install -r requirements.txt

# Initialize Database
python -c "from app import app, db; app.app_context().push(); db.create_all()"

# Start the Backend API
python app.py
```
*The backend will run on `http://localhost:8000`.*

### 2. Start the Telegram Bot
Open a **second terminal** and run:
```bash
cd backend
source venv/bin/activate
python bot.py
```

### 3. Frontend Setup
Open a **third terminal** and run:
```bash
# Install dependencies
npm install

# Start the development server
npm run dev
```
*The frontend will run on `http://localhost:5173` (or similar).*

## 📁 Project Structure

```
nesco/
├── backend/              # Flask API + Telegram Bot
│   ├── app.py           # Flask backend API
│   ├── bot.py           # Telegram bot client
│   ├── requirements.txt # Python dependencies
│   ├── SETUP.md         # Detailed setup instructions
│   ├── README.md        # Backend documentation
│   ├── .env.example     # Environment template
│   └── test_connection.py # Connection test script
├── src/                  # Frontend React application
└── public/              # Static assets
```

## 🤖 Bot Commands

- `/start` - Initialize bot
- `/add` - Add a new meter
- `/list` - List all your meters  
- `/check` - Check balances
- `/report` - View current month's usage summary
- `/remove` - Remove a meter
- `/minbalance` - Set low balance alert
- `/reminder` - Toggle daily reminders
- `/help` - Show help

## 🔧 Technology Stack

**Backend:**
- Python 3.11+
- Flask (API server)
- PostgreSQL (database)
- SQLAlchemy (ORM)
- python-telegram-bot (bot framework)
- BeautifulSoup4 (web scraping)

**Frontend:**
- React + TypeScript
- Vite (build tool)
- TailwindCSS (styling)

## 📖 Documentation

- **[Backend Setup Guide](backend/SETUP.md)** - Complete setup instructions for the Telegram bot
- **[Backend API Documentation](backend/README.md)** - API endpoints and reference
- **[Test Connection Script](backend/test_connection.py)** - Verify your setup

## 🚢 Deployment

### Heroku (Recommended)

The app is configured for easy Heroku deployment:

```bash
cd backend
heroku create your-app-name
heroku addons:create heroku-postgresql:essential-0
git push heroku main
heroku ps:scale web=1 worker=1
```

See [SETUP.md](backend/SETUP.md) for detailed deployment instructions.

### Other Platforms

The backend can run on any platform that supports Python and PostgreSQL:
- DigitalOcean App Platform
- Railway
- Render
- AWS/GCP/Azure

## 🔒 Security

- Never commit `.env` files
- Keep bot tokens private
- Use HTTPS in production
- Secure your database with strong passwords
- Monitor logs for suspicious activity

## 📝 License

This project is open source and available under the MIT License.

## 🤝 Contributing

Contributions are welcome! Please feel free to submit a Pull Request.

## 📧 Support

Having issues? Check out:
1. [Setup Guide](backend/SETUP.md) - Step-by-step instructions
2. Run `python test_connection.py` - Diagnose configuration issues
3. [Troubleshooting Section](backend/SETUP.md#troubleshooting) - Common problems and solutions

## ⭐ Acknowledgments

- NESCO for providing the prepaid meter service
- Telegram for the Bot API
- The open-source community

---

**Ready to get started?** Head over to the [Backend Setup Guide](backend/SETUP.md)!