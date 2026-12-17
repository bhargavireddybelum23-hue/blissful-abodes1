# Blissful Abodes — Complete Project Documentation

## 1. Project Overview

**Blissful Abodes** is a cloud-based hotel booking and operations management platform built with the **Python Flask** web framework and the **AWS SDK for Python (Boto3)**. It serves three distinct user personas—**Hotel Guests**, **Hotel Staff**, and **System Administrators**—using role-based access control (RBAC) backed by **Amazon DynamoDB**, **Amazon SNS**, **AWS IAM**, and **Amazon EC2**.

---

## 2. System Architecture

```text
+-------------------------------------------------------------------+
|                        Clients (Web Browsers)                     |
|            Guests          |          Staff         |    Admins   |
+-------------------------------------------------------------------+
                                  |
                                  v
+-------------------------------------------------------------------+
|                   Amazon EC2 (Ubuntu / Amazon Linux)              |
|            Flask App (app.py) served via Gunicorn / Nginx         |
|          EC2 Instance Profile (AWS IAM Role attached)             |
+-------------------------------------------------------------------+
        |                         |                         |
        v                         v                         v
+---------------+       +-------------------+      +----------------+
| Amazon        |       | Amazon SNS        |      | AWS IAM / STS  |
| DynamoDB      |       | Standard Topic    |      | Caller Identity|
| (4 Tables)    |       | (Email Alerts)    |      | & Least-Priv   |
+---------------+       +-------------------+      +----------------+
```

### User Roles & Capabilities
1. **Hotel Guests (`guest`)**:
   - Register an account and sign in securely (Werkzeug PBKDF2 password hashing).
   - Search and filter rooms by check-in/check-out dates, room category, guest capacity, and nightly rate.
   - Reserve available rooms with date-overlap validation and real-time cost calculation.
   - View booking history, cancellation options, and automated SNS confirmation statuses.
2. **Hotel Staff (`staff`)**:
   - Monitor live room availability across four operational states: `available`, `occupied`, `cleaning`, and `maintenance`.
   - Update room statuses in real time and sync via `/api/rooms/availability`.
   - Process guest check-ins (automatically marks room `occupied`) and check-outs (automatically marks room `cleaning`).
3. **Administrators (`admin`)**:
   - View system-wide analytics: total revenue, occupancy percentage, active bookings, and revenue breakdown by room type.
   - Manage user roles (`guest`, `staff`, `admin`) and enable/disable user accounts.
   - Add or delete hotel rooms from inventory.
   - Inspect audit logs and real-time AWS infrastructure health (DynamoDB tables, SNS configuration, STS IAM identity, and EC2 IMDSv2 metadata).

---

## 3. Amazon DynamoDB Database Design

Blissful Abodes uses **4 dedicated DynamoDB tables**, each designed with a single String **Partition Key** for simplicity, scalability, and straightforward Boto3 integration.

| # | Table Name | Partition Key | Type | Purpose & Key Attributes |
| :- | :--- | :--- | :--- | :--- |
| 1 | `BlissfulAbodes_Users` | `user_id` | String (`S`) | Stores registered users (`user_id`, `full_name`, `email`, `phone`, `password_hash`, `role`, `is_active`, `created_at`) |
| 2 | `BlissfulAbodes_Rooms` | `room_id` | String (`S`) | Stores room catalog & live status (`room_id`, `room_number`, `title`, `room_type`, `price_per_night`, `capacity`, `bed_type`, `amenities`, `description`, `image_url`, `status`, `created_at`) |
| 3 | `BlissfulAbodes_Bookings` | `booking_id` | String (`S`) | Stores reservations (`booking_id`, `user_id`, `guest_name`, `guest_email`, `room_id`, `room_number`, `room_title`, `check_in`, `check_out`, `nights`, `guests_count`, `total_price`, `special_requests`, `status`, `notification_sent`, `notification_detail`, `created_at`) |
| 4 | `BlissfulAbodes_AuditLogs` | `log_id` | String (`S`) | Stores security & operational events (`log_id`, `actor_id`, `actor_role`, `action`, `target_id`, `details`, `timestamp`) |

### Step-by-Step: Create DynamoDB Tables Manually in AWS Console

Repeat the following steps for each of the 4 tables in your chosen AWS Region (e.g., `us-east-1`):

1. Sign in to the **AWS Management Console** and search for **DynamoDB**.
2. Confirm your **AWS Region** in the top-right corner matches your `.env` `AWS_REGION` (default: `us-east-1`).
3. Click **Create table** (orange button).
4. Enter the exact **Table name** and **Partition key** from the table above:
   - **Table 1**: Table name = `BlissfulAbodes_Users` | Partition key = `user_id` | Type = `String`
   - **Table 2**: Table name = `BlissfulAbodes_Rooms` | Partition key = `room_id` | Type = `String`
   - **Table 3**: Table name = `BlissfulAbodes_Bookings` | Partition key = `booking_id` | Type = `String`
   - **Table 4**: Table name = `BlissfulAbodes_AuditLogs` | Partition key = `log_id` | Type = `String`
5. Leave **Sort key** empty.
6. Under **Table settings**, select **Customize settings** or keep **Default settings** (On-demand capacity mode is recommended for beginners so you pay only per request with zero idle cost).
7. Click **Create table** and wait until each table status becomes **Active**.

### How `app.py` Connects to DynamoDB
`app.py` initializes `boto3.resource("dynamodb", region_name=AWS_REGION)` and `boto3.client("dynamodb", region_name=AWS_REGION)` inside the `CloudDataStore` class. It converts Python `float` values to `Decimal` before `put_item()` and converts `Decimal` back to `int`/`float` after `get_item()` or `scan()`.

---

## 4. Amazon SNS Setup (Automated Email Confirmations)

1. Open **Amazon SNS** in the AWS Management Console (same region as DynamoDB).
2. Click **Topics** &rarr; **Create topic**.
3. Choose **Standard** as the type.
4. Enter Name: `BlissfulAbodesNotifications` and click **Create topic**.
5. Copy the generated **Topic ARN** (e.g., `arn:aws:sns:us-east-1:123456789012:BlissfulAbodesNotifications`).
6. Click **Create subscription**:
   - **Protocol**: `Email`
   - **Endpoint**: Enter the email address where confirmations/alerts should be delivered.
7. Open that email inbox and click **Confirm subscription** in the AWS verification email.
8. Add the Topic ARN to your `.env` file as `SNS_TOPIC_ARN`.
   - Optional: Set `SNS_AUTO_SUBSCRIBE=true` if you want newly registered guests to automatically receive an SNS email subscription confirmation request.

---

## 5. AWS IAM Access Control Setup

Never hardcode AWS root keys in application code. Instead, create an **IAM Role** (for EC2 deployment) or a **least-privilege IAM Policy** attached to a dedicated IAM User (for local AWS testing).

### Least-Privilege IAM Policy JSON

Replace `YOUR_REGION` and `YOUR_ACCOUNT_ID` with your AWS Region and 12-digit Account ID:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "BlissfulAbodesDynamoDBAccess",
      "Effect": "Allow",
      "Action": [
        "dynamodb:GetItem",
        "dynamodb:PutItem",
        "dynamodb:UpdateItem",
        "dynamodb:DeleteItem",
        "dynamodb:Scan",
        "dynamodb:Query",
        "dynamodb:DescribeTable"
      ],
      "Resource": [
        "arn:aws:dynamodb:YOUR_REGION:YOUR_ACCOUNT_ID:table/BlissfulAbodes_Users",
        "arn:aws:dynamodb:YOUR_REGION:YOUR_ACCOUNT_ID:table/BlissfulAbodes_Rooms",
        "arn:aws:dynamodb:YOUR_REGION:YOUR_ACCOUNT_ID:table/BlissfulAbodes_Bookings",
        "arn:aws:dynamodb:YOUR_REGION:YOUR_ACCOUNT_ID:table/BlissfulAbodes_AuditLogs"
      ]
    },
    {
      "Sid": "BlissfulAbodesSNSPublish",
      "Effect": "Allow",
      "Action": [
        "sns:Publish",
        "sns:Subscribe"
      ],
      "Resource": "arn:aws:sns:YOUR_REGION:YOUR_ACCOUNT_ID:BlissfulAbodesNotifications"
    }
  ]
}
```

### Creating the EC2 IAM Role in AWS Console
1. Open **IAM** &rarr; **Policies** &rarr; **Create policy** &rarr; **JSON**, paste the policy above, and save it as `BlissfulAbodesAppPolicy`.
2. Go to **Roles** &rarr; **Create role**.
3. Choose **AWS service** &rarr; **EC2** &rarr; **Next**.
4. Attach `BlissfulAbodesAppPolicy` and name the role `BlissfulAbodesEC2Role`.

---

## 6. Amazon EC2 Deployment Guide

### Step 1: Launch EC2 Instance
1. Open **EC2** &rarr; **Launch instance**.
2. Name: `blissful-abodes-server`
3. AMI: **Ubuntu Server 24.04 LTS** or **Amazon Linux 2023** (`t2.micro` / `t3.micro`).
4. **Security Group** Inbound Rules:
   - SSH (`22`) from Your IP
   - HTTP (`80`) from `0.0.0.0/0` (if using Nginx reverse proxy) or Custom TCP (`5000`) from `0.0.0.0/0`
5. Under **Advanced details** &rarr; **IAM instance profile**, select `BlissfulAbodesEC2Role`.
6. Launch the instance and connect via SSH.

### Step 2: Install & Run the Application on EC2 (Ubuntu)

```bash
# 1. Update packages & install Python + pip
sudo apt update && sudo apt install -y python3 python3-pip python3-venv

# 2. Upload or clone your blissful-abodes project folder to ~/blissful-abodes
cd ~/blissful-abodes

# 3. Create virtual environment and install dependencies
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt

# 4. Configure environment variables
cp .env.example .env
nano .env
# Set FLASK_SECRET_KEY, APP_STORAGE_MODE=dynamodb, AWS_REGION, and SNS_TOPIC_ARN

# 5. Start with Gunicorn (production WSGI server)
gunicorn -w 4 -b 0.0.0.0:5000 app:app
```

Verify the health endpoint at `http://<EC2_PUBLIC_IP>:5000/health` and inspect the **Admin Analytics** dashboard to confirm DynamoDB, SNS, IAM STS, and EC2 IMDSv2 all show active status.

---

## 7. Application Endpoints Reference

| Route | Method(s) | Access Role | Description |
| :--- | :--- | :--- | :--- |
| `/` | `GET` | Public | Landing page, search dock, featured rooms |
| `/rooms` | `GET` | Public | Full room catalog with date, price, guest & type filters |
| `/book/<room_id>` | `GET`, `POST` | Authenticated | Room reservation form with date validation & SNS confirmation |
| `/register` | `GET`, `POST` | Public | Guest account registration |
| `/login` | `GET`, `POST` | Public | Role-aware sign-in |
| `/logout` | `GET` | Authenticated | Clear user session |
| `/guest/dashboard` | `GET` | Guest+ | Guest booking history & SNS alert tracking |
| `/booking/<id>/cancel` | `POST` | Owner / Staff / Admin | Cancel reservation & trigger SNS cancellation alert |
| `/staff/dashboard` | `GET` | Staff / Admin | Real-time room availability board & check-in/out desk |
| `/staff/room/<id>/status` | `POST` | Staff / Admin | Update room state (`available`, `occupied`, `cleaning`, `maintenance`) |
| `/staff/booking/<id>/status` | `POST` | Staff / Admin | Check guest in or out |
| `/admin/dashboard` | `GET` | Admin | Revenue analytics, user roles, room CRUD, audit logs, AWS health |
| `/admin/users/<id>/update` | `POST` | Admin | Update user role or active status |
| `/admin/rooms/add` | `POST` | Admin | Create a new room |
| `/admin/rooms/<id>/delete` | `POST` | Admin | Remove a room without active bookings |
| `/api/rooms/availability` | `GET` | Public | JSON feed of current room statuses |
| `/health` | `GET` | Public | EC2 / Load Balancer health check endpoint |
