# Blissful Abodes — Cloud-Based Hotel Booking Platform

**Blissful Abodes** is a full-stack cloud hotel reservation and management platform built with **Python Flask** and **AWS Boto3**, integrating **Amazon DynamoDB**, **Amazon SNS**, **AWS IAM**, and **Amazon EC2**.

---

## Key Features

- **Guest Portal**: Account registration, room browsing with live availability & date filtering, dynamic stay pricing, instant reservations, booking cancellation, and automated **AWS SNS** confirmation alerts.
- **Staff Operations Portal**: Real-time room status tracker (`available`, `occupied`, `cleaning`, `maintenance`), quick status updates, live feed sync, and guest check-in / check-out workflows.
- **Administrator Portal**: System analytics (total revenue, occupancy rate, revenue by room category), user role & access control (`guest`, `staff`, `admin`), room inventory management, audit logs, and live **AWS Infrastructure Health** monitoring (DynamoDB, SNS, IAM STS, EC2 IMDSv2).

---

## Project Folder Structure

```text
blissful-abodes/
├── app.py                  # Complete Flask backend + Boto3 AWS integrations
├── requirements.txt        # Python dependencies
├── .env.example            # Environment variable template
├── README.md               # Quick-start guide
├── DOCUMENTATION.md        # Complete architecture, AWS Console & EC2 guide
└── templates/              # All HTML, CSS & JS inside template files (no static/ folder)
    ├── base.html
    ├── index.html
    ├── rooms.html
    ├── book.html
    ├── login.html
    ├── register.html
    ├── guest_dashboard.html
    ├── staff_dashboard.html
    └── admin_dashboard.html
```

---

## Quick Start (Local Development)

1. **Create & activate a virtual environment**:
   ```bash
   python -m venv venv
   # Windows PowerShell:
   .\venv\Scripts\Activate.ps1
   # Linux / macOS:
   source venv/bin/activate
   ```
2. **Install dependencies**:
   ```bash
   pip install -r requirements.txt
   ```
3. **Run the application**:
   ```bash
   python app.py
   ```
4. Open `http://127.0.0.1:5000` in your browser.

> **Smart Auto Mode**: By default (`APP_STORAGE_MODE=auto`), `app.py` connects to **Amazon DynamoDB** automatically when valid AWS credentials and tables exist. If AWS is not configured yet, it seamlessly starts in **Local Demo Mode** (`local_db.json`) so you can test the entire platform right away.

---

## Default Demo Accounts

| Role | Email | Password |
| :--- | :--- | :--- |
| **Guest** | `guest@blissfulabodes.com` | `Guest@123` |
| **Staff** | `staff@blissfulabodes.com` | `Staff@123` |
| **Administrator** | `admin@blissfulabodes.com` | `Admin@123` |

For full DynamoDB table creation instructions, IAM policies, SNS topic setup, and EC2 deployment steps, see [DOCUMENTATION.md](DOCUMENTATION.md).
