# 🚀 A TAO Tool TG Bot (Telegram Account & Session Manager)

A powerful, high-performance Telegram Bot built with Python, Telethon, and Opentele for bulk Telegram session management, live checking, TData conversion, 2FA management, device logout, spam check, and account administration.

Designed for 24/7 cloud deployment on **[Railway](https://railway.com/)** and **GitHub**.

---

## 🌟 Key Features

- 🟢 **Live Account Checker**: Check alive/dead status, country flag, 2FA status, and passkey.
- 📁 **Bi-directional Conversion**: Convert `TData -> Session` and `Session -> TData`.
- 🔐 **2FA Password Security**: Set 2FA, remove 2FA, change passwords, and request 7-day resets.
- 📱 **Session Device Management**: List connected devices and terminate/logout other sessions.
- 🗃️ **Recreation Recovery**: Use `/resendrecreated` to resend your latest recreated-session ZIP; recreation output is retained for up to 24 hours.
- 🛡️ **SpamBot & Limit Verification**: Check account restrictions and contact limits.
- 📩 **OTP Code Delivery**: Read and forward Telegram login codes instantly.
- 📦 **File Tools**: Merge ZIP files, rename ZIP archives, and bulk forward messages.
- ⚡ **24/7 Production Engine**: Asynchronous keepalive, auto-reconnect, and rate-limit handling.

---

## 🛠️ Project Structure

```text
├── bot.py                  # Core Telegram Bot engine
├── admin_config.json       # Admin whitelist, user permissions, and settings
├── Dockerfile              # Docker container definition for Railway
├── Procfile                # Process file for cloud builders (worker: python bot.py)
├── railway.json            # Railway deployment configuration
├── runtime.txt             # Python runtime specification (3.11.9)
├── requirements.txt        # Production dependencies (headless / cloud)
├── requirements-gui.txt    # Optional dependencies for local desktop GUI
├── .env.example            # Environment variables template
├── .gitignore              # Git ignore rules (protects sessions & keys)
└── telegram_bot_logo.jpg   # Bot logo / avatar image
```

---

## 🚀 How to Deploy on Railway with GitHub

### Step 1: Push Code to GitHub

Open PowerShell or Terminal in this project directory:

```bash
# 1. Initialize Git (if not already done)
git init

# 2. Add all files to staging
git add .

# 3. Create initial commit
git commit -m "Deploy A TAO Tool TG Bot to Railway"

# 4. Set main branch
git branch -M main

# 5. Connect to your GitHub repository (replace with your repo URL)
git remote add origin https://github.com/YOUR_USERNAME/YOUR_REPOSITORY.git

# 6. Push to GitHub
git push -u origin main
```

---

### Step 2: Deploy on Railway (https://railway.com/)

1. Open **[https://railway.com/](https://railway.com/)** and log in with your GitHub account.
2. Click **"+ New Project"** -> Select **"Deploy from GitHub repo"**.
3. Choose your repository from the list.
4. Click **"Deploy Now"**. Railway will automatically detect the `Dockerfile` or `Procfile` and begin building.

---

### Step 3: Configure Environment Variables in Railway

In your Railway project dashboard:
1. Click on your deployed service.
2. Go to the **"Variables"** tab.
3. Click **"+ New Variable"** or **"Raw Editor"** and add:

| Variable Name | Default / Example Value | Description |
|---|---|---|
| `BOT_TOKEN` | Your private token | Telegram Bot Token from [@BotFather](https://t.me/BotFather) |
| `API_ID` | Your API ID | Telegram API ID from [my.telegram.org](https://my.telegram.org) |
| `API_HASH` | Your API hash | Telegram API Hash |
| `ADMIN_ID` | Your Telegram user ID | Owner's Telegram User ID |
| `PERSISTENT_DATA_DIR` | `/app/data` | Persistent Storage Mount Path (Railway Volume) |
| `MAX_CONCURRENT_TASKS` | `20` | Max simultaneous tasks |

---

### Step 4: Attach Persistent Volume (Optional but Recommended)

To keep your session files, admin whitelist, and user language preferences permanently across redeployments:
1. In Railway, right click the canvas or click **"+ Create"** -> **"Volume"**.
2. Connect the volume to your `worker` service.
3. In Volume Settings, set **Mount Path** to `/app/data` (matches your `worker-volume`).
4. The bot will automatically detect `/app/data`, seed initial configs, and store all sessions persistently.

4. Railway will automatically redeploy with the environment variables.
5. Check the **"Deployments"** -> **"View Logs"** tab: You will see:
   ```
   🚀 A tao Tool TG Bot starting...
   ✅ Online and ready: Clean All Tools Direct Grid without Reset Button!
   ```

---

## 💻 Running Locally (Optional)

To run the bot locally on your computer:

```bash
# Install dependencies
pip install -r requirements.txt

# Run the bot
python bot.py
```
