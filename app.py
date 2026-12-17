"""
Blissful Abodes - Cloud-Based Hotel Booking & Nearby Discovery Platform
-----------------------------------------------------------------------
Backend powered by Python Flask & AWS SDK (Boto3).
Integrates:
  - Amazon DynamoDB (Users, Hotels, Rooms, Bookings, AuditLogs tables)
  - Amazon SNS (Automated email confirmations & alerts)
  - AWS IAM (STS caller identity verification & RBAC)
  - Amazon EC2 (IMDSv2 instance metadata & /health endpoint for ALB)
  - Google Places / Maps API (with OpenStreetMap Nominatim + Overpass fallback)
  - Indian Rupee (INR / ₹) Pricing & GST Tax Breakdown Engine
"""

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from functools import wraps
import json
import os
import urllib.error
import urllib.parse
import urllib.request
import uuid

import boto3
from botocore.exceptions import BotoCoreError, ClientError, NoCredentialsError
from flask import (
    Flask,
    Response,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from werkzeug.security import check_password_hash, generate_password_hash

from hotel_data import get_starter_bookings, get_starter_hotels, get_starter_rooms
from hotel_finder import (
    build_price_comparison_summary,
    enrich_blissful_hotel,
    format_ist_timestamp,
    get_google_api_key,
    get_google_maps_browser_key,
    lookup_external_hotel,
    reverse_geocode,
    search_nearby_hotels,
)
from pricing import (
    calculate_booking_breakdown,
    format_inr,
    format_inr_exact,
)

# Load .env file if python-dotenv is installed
try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass


# ---------------------------------------------------------------------------
# Application & AWS Configuration
# ---------------------------------------------------------------------------

app = Flask(__name__, template_folder="templates")
app.secret_key = os.environ.get(
    "FLASK_SECRET_KEY", "blissful-abodes-dev-secret-key-change-in-production"
)

AWS_REGION = os.environ.get("AWS_REGION", "ap-south-1")
APP_STORAGE_MODE = os.environ.get("APP_STORAGE_MODE", "auto").lower()

DYNAMODB_TABLES = {
    "users": {
        "name": os.environ.get("DYNAMODB_USERS_TABLE", "BlissfulAbodes_Users"),
        "pk": "user_id",
    },
    "hotels": {
        "name": os.environ.get("DYNAMODB_HOTELS_TABLE", "BlissfulAbodes_Hotels"),
        "pk": "hotel_id",
    },
    "rooms": {
        "name": os.environ.get("DYNAMODB_ROOMS_TABLE", "BlissfulAbodes_Rooms"),
        "pk": "room_id",
    },
    "bookings": {
        "name": os.environ.get("DYNAMODB_BOOKINGS_TABLE", "BlissfulAbodes_Bookings"),
        "pk": "booking_id",
    },
    "logs": {
        "name": os.environ.get("DYNAMODB_LOGS_TABLE", "BlissfulAbodes_AuditLogs"),
        "pk": "log_id",
    },
}

SNS_TOPIC_ARN = os.environ.get("SNS_TOPIC_ARN", "")
SNS_AUTO_SUBSCRIBE = os.environ.get("SNS_AUTO_SUBSCRIBE", "false").lower() == "true"

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
LOCAL_DB_PATH = os.path.join(BASE_DIR, "local_db.json")


# ---------------------------------------------------------------------------
# Template Filters (INR Currency Formatting)
# ---------------------------------------------------------------------------


@app.template_filter("inr")
def jinja_format_inr(value):
    return format_inr(value, decimals=0)


@app.template_filter("inr_exact")
def jinja_format_inr_exact(value):
    return format_inr_exact(value)


# ---------------------------------------------------------------------------
# DynamoDB Serialization Helpers
# ---------------------------------------------------------------------------


def _to_dynamodb(obj):
    """Convert Python floats into Decimal for DynamoDB compatibility."""
    if isinstance(obj, float):
        return Decimal(str(round(obj, 2)))
    if isinstance(obj, dict):
        return {k: _to_dynamodb(v) for k, v in obj.items() if v is not None}
    if isinstance(obj, list):
        return [_to_dynamodb(v) for v in obj]
    return obj


def _from_dynamodb(obj):
    """Convert DynamoDB Decimal objects back into Python int/float."""
    if isinstance(obj, Decimal):
        return int(obj) if obj % 1 == 0 else float(obj)
    if isinstance(obj, dict):
        return {k: _from_dynamodb(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_from_dynamodb(v) for v in obj]
    return obj


def _now_iso():
    """Return current UTC timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------------------
# Storage Layer (AWS DynamoDB with Automatic Local Fallback)
# ---------------------------------------------------------------------------


class CloudDataStore:
    """
    Unified data layer that connects to Amazon DynamoDB using Boto3.
    When APP_STORAGE_MODE is 'auto' and AWS credentials/tables are not yet
    configured, it gracefully falls back to a local JSON file (local_db.json).
    """

    def __init__(self):
        self.mode = "local"
        self.dynamodb_resource = None
        self.dynamodb_client = None
        self.connection_note = "Not initialized"
        self.local_only_tables = set()
        self._init_storage()

    def _init_storage(self):
        if APP_STORAGE_MODE == "local":
            self.mode = "local"
            self.connection_note = "Forced local JSON mode via APP_STORAGE_MODE=local"
            self._ensure_local_file()
            return

        try:
            self.dynamodb_resource = boto3.resource("dynamodb", region_name=AWS_REGION)
            self.dynamodb_client = boto3.client("dynamodb", region_name=AWS_REGION)
            users_table_name = DYNAMODB_TABLES["users"]["name"]
            self.dynamodb_client.describe_table(TableName=users_table_name)
            self.mode = "dynamodb"
            self.connection_note = f"Connected to Amazon DynamoDB ({AWS_REGION})"
            # Check optional/newer tables such as hotels
            for key, cfg in DYNAMODB_TABLES.items():
                try:
                    self.dynamodb_client.describe_table(TableName=cfg["name"])
                except ClientError:
                    self.local_only_tables.add(key)
                    self._ensure_local_file()
        except (NoCredentialsError, ClientError, BotoCoreError) as exc:
            if APP_STORAGE_MODE == "dynamodb":
                raise RuntimeError(
                    f"APP_STORAGE_MODE=dynamodb failed to connect: {exc}"
                ) from exc
            self.mode = "local"
            self.connection_note = (
                f"Local Demo Mode active (AWS DynamoDB unavailable: {type(exc).__name__})"
            )
            self._ensure_local_file()

    def _ensure_local_file(self):
        if not os.path.exists(LOCAL_DB_PATH):
            empty_data = {key: {} for key in DYNAMODB_TABLES}
            with open(LOCAL_DB_PATH, "w", encoding="utf-8") as fh:
                json.dump(empty_data, fh, indent=2)

    def _read_local(self):
        self._ensure_local_file()
        with open(LOCAL_DB_PATH, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        for key in DYNAMODB_TABLES:
            data.setdefault(key, {})
        return data

    def _write_local(self, data):
        with open(LOCAL_DB_PATH, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2)

    def _use_dynamo(self, table_key):
        return self.mode == "dynamodb" and table_key not in self.local_only_tables

    def get_all(self, table_key):
        table_cfg = DYNAMODB_TABLES[table_key]
        if self._use_dynamo(table_key):
            table = self.dynamodb_resource.Table(table_cfg["name"])
            items = []
            response = table.scan()
            items.extend(response.get("Items", []))
            while "LastEvaluatedKey" in response:
                response = table.scan(
                    ExclusiveStartKey=response["LastEvaluatedKey"]
                )
                items.extend(response.get("Items", []))
            return [_from_dynamodb(item) for item in items]

        data = self._read_local()
        return list(data.get(table_key, {}).values())

    def get_by_id(self, table_key, item_id):
        table_cfg = DYNAMODB_TABLES[table_key]
        pk = table_cfg["pk"]
        if self._use_dynamo(table_key):
            table = self.dynamodb_resource.Table(table_cfg["name"])
            response = table.get_item(Key={pk: item_id})
            item = response.get("Item")
            return _from_dynamodb(item) if item else None

        data = self._read_local()
        return data.get(table_key, {}).get(item_id)

    def put(self, table_key, item):
        table_cfg = DYNAMODB_TABLES[table_key]
        pk = table_cfg["pk"]
        if self._use_dynamo(table_key):
            table = self.dynamodb_resource.Table(table_cfg["name"])
            table.put_item(Item=_to_dynamodb(item))
            return item

        data = self._read_local()
        data.setdefault(table_key, {})[item[pk]] = item
        self._write_local(data)
        return item

    def delete(self, table_key, item_id):
        table_cfg = DYNAMODB_TABLES[table_key]
        pk = table_cfg["pk"]
        if self._use_dynamo(table_key):
            table = self.dynamodb_resource.Table(table_cfg["name"])
            table.delete_item(Key={pk: item_id})
            return

        data = self._read_local()
        if item_id in data.get(table_key, {}):
            del data[table_key][item_id]
            self._write_local(data)


store = CloudDataStore()


# ---------------------------------------------------------------------------
# AWS SNS, IAM & EC2 Integration Helpers
# ---------------------------------------------------------------------------


def send_sns_notification(subject, message, event_type="BOOKING_ALERT"):
    """Publish an automated notification to Amazon SNS using Boto3."""
    if not SNS_TOPIC_ARN or "123456789012" in SNS_TOPIC_ARN:
        return False, "Simulated locally (set a real SNS_TOPIC_ARN to send AWS emails)"

    try:
        sns_client = boto3.client("sns", region_name=AWS_REGION)
        response = sns_client.publish(
            TopicArn=SNS_TOPIC_ARN,
            Subject=subject[:100],
            Message=message,
            MessageAttributes={
                "event_type": {
                    "DataType": "String",
                    "StringValue": event_type,
                }
            },
        )
        msg_id = response.get("MessageId", "unknown")
        return True, f"SNS MessageId: {msg_id}"
    except (NoCredentialsError, ClientError, BotoCoreError) as exc:
        return False, f"SNS fallback ({type(exc).__name__}): {exc}"


def subscribe_email_to_sns(email):
    """Optionally subscribe a newly registered guest email to the SNS Topic."""
    if not SNS_AUTO_SUBSCRIBE or not SNS_TOPIC_ARN or "123456789012" in SNS_TOPIC_ARN:
        return False, "Auto-subscribe disabled"
    try:
        sns_client = boto3.client("sns", region_name=AWS_REGION)
        sns_client.subscribe(
            TopicArn=SNS_TOPIC_ARN,
            Protocol="email",
            Endpoint=email,
        )
        return True, "SNS confirmation email sent"
    except (NoCredentialsError, ClientError, BotoCoreError) as exc:
        return False, str(exc)


def get_iam_identity():
    """Verify current AWS IAM User or EC2 Instance Role via AWS STS."""
    try:
        sts = boto3.client("sts", region_name=AWS_REGION)
        identity = sts.get_caller_identity()
        return {
            "connected": True,
            "account": identity.get("Account"),
            "arn": identity.get("Arn"),
            "user_id": identity.get("UserId"),
        }
    except (NoCredentialsError, ClientError, BotoCoreError) as exc:
        return {
            "connected": False,
            "error": str(exc),
        }


def get_ec2_metadata():
    """Fetch EC2 instance metadata using IMDSv2."""
    base_url = "http://169.254.169.254/latest"
    try:
        token_req = urllib.request.Request(
            f"{base_url}/api/token",
            method="PUT",
            headers={"X-aws-ec2-metadata-token-ttl-seconds": "60"},
        )
        with urllib.request.urlopen(token_req, timeout=0.4) as resp:
            token = resp.read().decode("utf-8")

        def _fetch_meta(path):
            req = urllib.request.Request(
                f"{base_url}/meta-data/{path}",
                headers={"X-aws-ec2-metadata-token": token},
            )
            with urllib.request.urlopen(req, timeout=0.4) as r:
                return r.read().decode("utf-8")

        return {
            "on_ec2": True,
            "instance_id": _fetch_meta("instance-id"),
            "instance_type": _fetch_meta("instance-type"),
            "availability_zone": _fetch_meta("placement/availability-zone"),
        }
    except (urllib.error.URLError, TimeoutError, OSError):
        return {
            "on_ec2": False,
            "environment": "Local / Non-EC2 Host",
        }


def get_aws_health_report():
    """Collect status of DynamoDB tables, SNS, IAM, and EC2 for the Admin panel."""
    tables_status = []
    for key, cfg in DYNAMODB_TABLES.items():
        status = "local-fallback"
        if store._use_dynamo(key) and store.dynamodb_client:
            try:
                desc = store.dynamodb_client.describe_table(TableName=cfg["name"])
                status = desc["Table"]["TableStatus"]
            except (ClientError, BotoCoreError):
                status = "missing-or-inaccessible"
        tables_status.append(
            {
                "logical_name": key.capitalize(),
                "table_name": cfg["name"],
                "partition_key": cfg["pk"],
                "status": status,
            }
        )

    return {
        "storage_mode": store.mode,
        "storage_note": store.connection_note,
        "region": AWS_REGION,
        "tables": tables_status,
        "sns_configured": bool(SNS_TOPIC_ARN and "123456789012" not in SNS_TOPIC_ARN),
        "sns_topic_arn": SNS_TOPIC_ARN or "Not configured",
        "iam": get_iam_identity(),
        "ec2": get_ec2_metadata(),
    }


def log_audit(actor_id, actor_role, action, target_id, details):
    """Record an administrative or booking event in BlissfulAbodes_AuditLogs."""
    entry = {
        "log_id": f"LOG-{uuid.uuid4().hex[:10].upper()}",
        "actor_id": actor_id or "system",
        "actor_role": actor_role or "system",
        "action": action,
        "target_id": target_id or "-",
        "details": details,
        "timestamp": _now_iso(),
    }
    store.put("logs", entry)


# ---------------------------------------------------------------------------
# Seed Initial Data (Users, Hotels, Rooms, Sample Bookings in INR)
# ---------------------------------------------------------------------------


def seed_initial_data():
    """Populate starter accounts, hotels, rooms, and INR sample bookings if empty."""
    now = _now_iso()
    existing_users = store.get_all("users")
    if not existing_users:
        demo_users = [
            {
                "user_id": "USR-GUEST-001",
                "full_name": "Aarav Sharma",
                "email": "guest@blissfulabodes.com",
                "phone": "+91 98450 11223",
                "password_hash": generate_password_hash("Guest@123"),
                "role": "guest",
                "is_active": True,
                "created_at": now,
            },
            {
                "user_id": "USR-STAFF-001",
                "full_name": "Maya Lin",
                "email": "staff@blissfulabodes.com",
                "phone": "+91 98450 22334",
                "password_hash": generate_password_hash("Staff@123"),
                "role": "staff",
                "is_active": True,
                "created_at": now,
            },
            {
                "user_id": "USR-ADMIN-001",
                "full_name": "Elena Vance",
                "email": "admin@blissfulabodes.com",
                "phone": "+91 98450 33445",
                "password_hash": generate_password_hash("Admin@123"),
                "role": "admin",
                "is_active": True,
                "created_at": now,
            },
        ]
        for user in demo_users:
            store.put("users", user)

    existing_hotels = store.get_all("hotels")
    if not existing_hotels:
        for hotel in get_starter_hotels(now):
            store.put("hotels", hotel)

    existing_rooms = store.get_all("rooms")
    if not existing_rooms:
        for room in get_starter_rooms(now):
            store.put("rooms", room)

    existing_bookings = store.get_all("bookings")
    if not existing_bookings:
        for bk in get_starter_bookings(now):
            store.put("bookings", bk)

        log_audit(
            "system",
            "system",
            "SEED_INITIAL_DATA",
            "ALL",
            "Initialized Blissful Abodes INR hotels, rooms, demo accounts, and bookings.",
        )


# ---------------------------------------------------------------------------
# Auth & Role-Based Access Control (RBAC)
# ---------------------------------------------------------------------------


def get_current_user():
    user_id = session.get("user_id")
    if not user_id:
        return None
    user = store.get_by_id("users", user_id)
    if not user or not user.get("is_active", True):
        session.clear()
        return None
    return user


def login_required(view_fn):
    @wraps(view_fn)
    def wrapped(*args, **kwargs):
        user = get_current_user()
        if not user:
            flash("Please sign in to access that page.", "warning")
            return redirect(url_for("login", next=request.full_path if request.query_string else request.path))
        return view_fn(*args, **kwargs)

    return wrapped


def roles_required(*allowed_roles):
    def decorator(view_fn):
        @wraps(view_fn)
        def wrapped(*args, **kwargs):
            user = get_current_user()
            if not user:
                flash("Please sign in to continue.", "warning")
                return redirect(url_for("login", next=request.path))
            if user.get("role") not in allowed_roles:
                flash(
                    "Access denied: your account role does not have permission for this dashboard.",
                    "danger",
                )
                return redirect(url_for("index"))
            return view_fn(*args, **kwargs)

        return wrapped

    return decorator


@app.context_processor
def inject_global_context():
    return {
        "current_user": get_current_user(),
        "storage_mode": store.mode,
        "storage_note": store.connection_note,
        "aws_region": AWS_REGION,
        "today_iso": date.today().isoformat(),
        "default_currency": "INR",
        "google_maps_api_key": get_google_maps_browser_key(),
    }


# ---------------------------------------------------------------------------
# Booking & Inventory Business Logic Helpers
# ---------------------------------------------------------------------------


def find_user_by_email(email):
    email_lower = email.strip().lower()
    for user in store.get_all("users"):
        if user.get("email", "").strip().lower() == email_lower:
            return user
    return None


def _all_rooms_normalized():
    rooms = store.get_all("rooms")
    for r in rooms:
        if not r.get("hotel_id"):
            r["hotel_id"] = "HTL-BA-BLR-01"
        if "ac_available" not in r:
            r["ac_available"] = True
    return rooms


def is_room_available_for_dates(room_id, check_in_str, check_out_str):
    """
    Validate that a room is not in maintenance and has no overlapping
    confirmed or checked_in reservations for [check_in, check_out).
    """
    room = store.get_by_id("rooms", room_id)
    if not room:
        return False, "Room not found."
    if room.get("status") == "maintenance":
        return False, "This room is currently under scheduled maintenance."

    try:
        req_in = date.fromisoformat(check_in_str)
        req_out = date.fromisoformat(check_out_str)
    except ValueError:
        return False, "Invalid check-in or check-out date format."

    if req_in < date.today():
        return False, "Check-in date cannot be in the past."
    if req_out <= req_in:
        return False, "Check-out date must be after check-in date."

    bookings = store.get_all("bookings")
    for bk in bookings:
        if bk.get("room_id") != room_id:
            continue
        if bk.get("status") not in ("confirmed", "checked_in"):
            continue
        bk_in = date.fromisoformat(bk["check_in"])
        bk_out = date.fromisoformat(bk["check_out"])
        if bk_in < req_out and req_in < bk_out:
            return (
                False,
                f"Room {room['room_number']} is already reserved from {bk['check_in']} to {bk['check_out']}.",
            )

    return True, "Room is available for your selected dates."


def build_hotel_availability_calendar(hotel_rooms, bookings, days=28):
    """Build a day-by-day availability calendar across a hotel's rooms."""
    active_bookings = [
        b for b in bookings if b.get("status") in ("confirmed", "checked_in")
    ]
    bookable_rooms = [r for r in hotel_rooms if r.get("status") != "maintenance"]
    total_bookable = len(bookable_rooms)
    room_ids = {r["room_id"] for r in bookable_rooms}

    today = date.today()
    calendar_days = []
    for offset in range(days):
        day = today + timedelta(days=offset)
        reserved_room_ids = set()
        for bk in active_bookings:
            if bk.get("room_id") not in room_ids:
                continue
            try:
                b_in = date.fromisoformat(bk["check_in"])
                b_out = date.fromisoformat(bk["check_out"])
            except ValueError:
                continue
            if b_in <= day < b_out:
                reserved_room_ids.add(bk["room_id"])
        free_count = max(0, total_bookable - len(reserved_room_ids))
        calendar_days.append(
            {
                "date_iso": day.isoformat(),
                "day_num": day.strftime("%d"),
                "month_short": day.strftime("%b"),
                "weekday": day.strftime("%a"),
                "free_rooms": free_count,
                "total_rooms": total_bookable,
                "available": free_count > 0,
            }
        )
    return calendar_days


# ---------------------------------------------------------------------------
# Public Routes (Home, Nearby Hotel Finder, Details, Compare, Rooms, Booking)
# ---------------------------------------------------------------------------


@app.route("/")
def index():
    rooms = sorted(_all_rooms_normalized(), key=lambda r: r.get("price_per_night", 0))
    hotels = store.get_all("hotels")
    hotel_map = {h["hotel_id"]: h for h in hotels}
    for r in rooms:
        h = hotel_map.get(r.get("hotel_id"), {})
        r["hotel_name"] = h.get("name", "Blissful Abodes")
        r["city"] = h.get("city", "Bengaluru")

    enriched_hotels = [
        enrich_blissful_hotel(h, rooms)
        for h in hotels
    ]
    available_count = sum(1 for r in rooms if r.get("status") == "available")
    return render_template(
        "index.html",
        featured_rooms=rooms[:3],
        featured_hotels=enriched_hotels[:3],
        total_rooms=len(rooms),
        total_hotels=len(hotels),
        available_count=available_count,
    )


@app.route("/nearby")
@app.route("/finder")
def nearby_hotels():
    """Interactive Nearby Hotel Finder, Map & Price Comparison workspace."""
    default_in = request.args.get("check_in") or (date.today() + timedelta(days=1)).isoformat()
    default_out = request.args.get("check_out") or (date.today() + timedelta(days=3)).isoformat()
    initial_query = request.args.get("q", "Bengaluru").strip()
    initial_radius = request.args.get("radius", type=int) or 10
    if initial_radius not in (2, 5, 10, 20):
        initial_radius = 10
    initial_guests = request.args.get("guests", type=int) or 2
    initial_sort = request.args.get("sort", "distance_asc")
    return render_template(
        "nearby_hotels.html",
        initial_query=initial_query,
        initial_radius=initial_radius,
        initial_guests=initial_guests,
        initial_sort=initial_sort,
        default_in=default_in,
        default_out=default_out,
    )


@app.route("/api/geocode/reverse")
def api_reverse_geocode():
    lat = request.args.get("lat", type=float)
    lng = request.args.get("lng", type=float)
    if lat is None or lng is None:
        return jsonify({"ok": False, "error": "Latitude and longitude are required."}), 400
    loc = reverse_geocode(lat, lng)
    return jsonify({"ok": True, "location": loc})


@app.route("/api/places/photo")
def api_places_photo():
    """Proxy Google Places photo media requests so API keys never leak to the browser."""
    photo_name = request.args.get("name", "").strip()
    api_key = get_google_api_key()
    if not api_key or not photo_name or not photo_name.startswith("places/"):
        return Response(status=404)
    url = (
        f"https://places.googleapis.com/v1/{urllib.parse.quote(photo_name, safe='/')}/media?"
        + urllib.parse.urlencode({"maxWidthPx": 900, "key": api_key})
    )
    try:
        req = urllib.request.Request(
            url, headers={"User-Agent": "BlissfulAbodesHotelFinder/2.0"}
        )
        with urllib.request.urlopen(req, timeout=8) as resp:
            content_type = resp.headers.get("Content-Type", "image/jpeg")
            return Response(resp.read(), mimetype=content_type)
    except Exception:
        return Response(status=404)


@app.route("/api/hotels/search")
def api_hotels_search():
    """
    Search nearby hotels by location text or GPS coordinates, apply filters,
    compute INR price comparisons, and generate intelligent recommendations.
    """
    query = request.args.get("q", "").strip()
    lat = request.args.get("lat", type=float)
    lng = request.args.get("lng", type=float)
    radius_km = request.args.get("radius", type=float) or 10.0
    check_in = request.args.get("check_in", "").strip()
    check_out = request.args.get("check_out", "").strip()
    guests = request.args.get("guests", type=int) or 1
    sort_by = request.args.get("sort", "distance_asc").strip()

    def _bool_arg(name):
        return request.args.get(name, "").lower() in ("1", "true", "yes", "on")

    filters = {
        "min_budget": request.args.get("min_budget", type=float),
        "max_budget": request.args.get("max_budget", type=float),
        "min_rating": request.args.get("min_rating", type=float),
        "max_distance": request.args.get("max_distance", type=float),
        "category": request.args.get("category", "").strip(),
        "ac_type": request.args.get("ac_type", "").strip(),
        "source": request.args.get("source", "").strip(),
        "free_wifi": _bool_arg("free_wifi"),
        "free_breakfast": _bool_arg("free_breakfast"),
        "swimming_pool": _bool_arg("swimming_pool"),
        "parking": _bool_arg("parking"),
        "restaurant": _bool_arg("restaurant"),
        "available_only": _bool_arg("available_only"),
    }

    all_hotels = store.get_all("hotels")
    all_rooms = _all_rooms_normalized()

    result = search_nearby_hotels(
        location_query=query,
        lat=lat,
        lng=lng,
        radius_km=radius_km,
        check_in=check_in,
        check_out=check_out,
        guests=guests,
        filters=filters,
        sort_by=sort_by,
        all_hotels=all_hotels,
        all_rooms=all_rooms,
        availability_fn=is_room_available_for_dates,
    )

    # Decorate each hotel with formatted INR display strings for clean client rendering
    for h in result.get("hotels", []):
        h["price_per_night_inr"] = (
            format_inr(h["price_per_night"]) if h.get("price_per_night") else None
        )
        h["highest_price_per_night_inr"] = (
            format_inr(h["highest_price_per_night"])
            if h.get("highest_price_per_night")
            else None
        )
        h["subtotal_inr"] = format_inr_exact(h["subtotal"]) if h.get("subtotal") is not None else None
        h["gst_amount_inr"] = format_inr_exact(h["gst_amount"]) if h.get("gst_amount") is not None else None
        h["additional_charges_inr"] = (
            format_inr_exact(h["additional_charges"])
            if h.get("additional_charges") is not None
            else None
        )
        h["discount_amount_inr"] = (
            format_inr_exact(h["discount_amount"])
            if h.get("discount_amount") is not None
            else None
        )
        h["total_price_inr"] = (
            format_inr_exact(h["total_price"]) if h.get("total_price") is not None else None
        )
        # Keep payload compact by summarizing nested rooms
        h["rooms_summary"] = [
            {
                "room_id": rm["room_id"],
                "title": rm["title"],
                "room_type": rm.get("room_type", "Standard"),
                "price_per_night": rm.get("price_per_night"),
                "price_inr": format_inr(rm.get("price_per_night")),
                "capacity": rm.get("capacity", 2),
                "is_available": rm.get("is_available_for_stay", rm.get("status") == "available"),
            }
            for rm in (h.get("rooms") or [])
        ]
        h.pop("rooms", None)

    comp = result.get("comparison_summary") or {}
    if comp.get("lowest_nightly") is not None:
        comp["lowest_nightly_inr"] = format_inr(comp["lowest_nightly"])
        comp["highest_nightly_inr"] = format_inr(comp["highest_nightly"])
        comp["lowest_total_inr"] = format_inr_exact(comp["lowest_total"])
        comp["highest_total_inr"] = format_inr_exact(comp["highest_total"])

    for bucket in (result.get("recommendations") or {}).values():
        for item in bucket.get("items", []):
            item["price_inr"] = (
                format_inr(item["price_per_night"])
                if item.get("price_per_night") is not None
                else None
            )

    status_code = 200 if result.get("ok") else 400
    return jsonify(result), status_code


@app.route("/hotel/<hotel_id>")
def hotel_detail(hotel_id):
    """Full Hotel Details page for a Blissful Abodes property."""
    hotel = store.get_by_id("hotels", hotel_id)
    if not hotel:
        flash("Hotel property not found.", "danger")
        return redirect(url_for("nearby_hotels"))

    check_in = request.args.get("check_in") or (date.today() + timedelta(days=1)).isoformat()
    check_out = request.args.get("check_out") or (date.today() + timedelta(days=3)).isoformat()
    guests = request.args.get("guests", type=int) or 2

    all_rooms = _all_rooms_normalized()
    enriched = enrich_blissful_hotel(
        hotel,
        all_rooms,
        check_in=check_in,
        check_out=check_out,
        guests=guests,
        availability_fn=is_room_available_for_dates,
    )

    hotel_rooms = []
    for rm in enriched.get("rooms", []):
        rm_copy = dict(rm)
        ok, avail_msg = is_room_available_for_dates(rm["room_id"], check_in, check_out)
        rm_copy["date_available"] = ok
        rm_copy["availability_note"] = avail_msg
        rm_copy["breakdown"] = calculate_booking_breakdown(
            nightly_rate=rm["price_per_night"],
            nights=enriched["nights"],
            gst_rate=hotel.get("gst_rate"),
            discount_pct=hotel.get("discount_pct", 0),
            discount_label=hotel.get("discount_label", ""),
            additional_charges=hotel.get("additional_charges", 0),
            additional_charges_detail=hotel.get("additional_charges_detail", ""),
        )
        hotel_rooms.append(rm_copy)

    bookings = store.get_all("bookings")
    calendar_days = build_hotel_availability_calendar(hotel_rooms, bookings, days=28)

    return render_template(
        "hotel_detail.html",
        hotel=enriched,
        hotel_rooms=hotel_rooms,
        calendar_days=calendar_days,
        check_in=check_in,
        check_out=check_out,
        guests=guests,
    )


@app.route("/hotel/<hotel_id>/review", methods=["POST"])
@login_required
def add_hotel_review(hotel_id):
    """Allow authenticated guests to submit a verified review stored in DynamoDB."""
    hotel = store.get_by_id("hotels", hotel_id)
    if not hotel:
        flash("Hotel not found.", "danger")
        return redirect(url_for("nearby_hotels"))

    user = get_current_user()
    rating = request.form.get("rating", type=int)
    title = request.form.get("title", "").strip()
    comment = request.form.get("comment", "").strip()

    if not rating or rating < 1 or rating > 5 or not comment:
        flash("Please provide a rating (1-5 stars) and a review comment.", "danger")
        return redirect(url_for("hotel_detail", hotel_id=hotel_id))

    user_bookings = [
        b
        for b in store.get_all("bookings")
        if b.get("user_id") == user["user_id"]
        and b.get("hotel_id") == hotel_id
        and b.get("status") != "cancelled"
    ]

    reviews = list(hotel.get("reviews") or [])
    reviews.insert(
        0,
        {
            "review_id": f"REV-{uuid.uuid4().hex[:8].upper()}",
            "guest_name": user["full_name"],
            "rating": rating,
            "title": title or "Guest Review",
            "comment": comment,
            "created_at": _now_iso(),
            "verified_stay": len(user_bookings) > 0,
        },
    )
    rated = [float(r["rating"]) for r in reviews if r.get("rating")]
    hotel["reviews"] = reviews
    hotel["review_count"] = len(reviews)
    hotel["star_rating"] = round(sum(rated) / len(rated), 1) if rated else hotel.get("star_rating")
    store.put("hotels", hotel)

    log_audit(
        user["user_id"],
        user["role"],
        "ADD_HOTEL_REVIEW",
        hotel_id,
        f"Submitted {rating}-star review for {hotel['name']}",
    )
    flash("Thank you! Your review has been published.", "success")
    return redirect(url_for("hotel_detail", hotel_id=hotel_id))


@app.route("/hotel/external")
def external_hotel_detail():
    """Detail view for a live external hotel listing (Google Places / OpenStreetMap)."""
    ext_id = request.args.get("id", "").strip()
    hotel = lookup_external_hotel(ext_id) if ext_id else None

    if not hotel:
        name = request.args.get("name", "").strip()
        lat = request.args.get("lat", type=float)
        lng = request.args.get("lng", type=float)
        if not name or lat is None or lng is None:
            flash("External hotel listing expired from cache. Please search again.", "warning")
            return redirect(url_for("nearby_hotels"))
        hotel = {
            "hotel_id": ext_id or "EXT-LIVE",
            "source": request.args.get("source", "openstreetmap"),
            "source_label": request.args.get("source_label", "External Live Listing"),
            "is_blissful_abodes": False,
            "is_bookable": False,
            "name": name,
            "category": request.args.get("category", "Hotel"),
            "address": request.args.get("address", "Address shown on map"),
            "lat": lat,
            "lng": lng,
            "distance_km": request.args.get("distance_km", type=float),
            "photos": [],
            "star_rating": request.args.get("rating", type=float),
            "review_count": request.args.get("reviews", type=int) or 0,
            "reviews": [],
            "check_in_time": "Contact property directly",
            "check_out_time": "Contact property directly",
            "contact_phone": request.args.get("phone", ""),
            "contact_email": "",
            "website": request.args.get("website", ""),
            "google_maps_uri": f"https://www.google.com/maps/search/?api=1&query={lat},{lng}",
            "facilities": [],
            "description": "Live external hotel listing.",
            "price_per_night": None,
            "price_level_label": request.args.get("price_level", ""),
            "price_updated_display": format_ist_timestamp(),
        }

    return render_template("external_hotel_detail.html", hotel=hotel)


@app.route("/compare")
def compare_hotels():
    """Side-by-side INR price, GST, discount, and facility comparison view."""
    ids_raw = request.args.get("ids", "").strip()
    check_in = request.args.get("check_in") or (date.today() + timedelta(days=1)).isoformat()
    check_out = request.args.get("check_out") or (date.today() + timedelta(days=3)).isoformat()
    guests = request.args.get("guests", type=int) or 2

    all_hotels = store.get_all("hotels")
    all_rooms = _all_rooms_normalized()
    hotel_map = {h["hotel_id"]: h for h in all_hotels}

    selected_ids = [x.strip() for x in ids_raw.split(",") if x.strip()]
    if not selected_ids:
        selected_ids = [h["hotel_id"] for h in all_hotels[:4]]

    compared = []
    for hid in selected_ids[:4]:
        if hid in hotel_map:
            compared.append(
                enrich_blissful_hotel(
                    hotel_map[hid],
                    all_rooms,
                    check_in=check_in,
                    check_out=check_out,
                    guests=guests,
                    availability_fn=is_room_available_for_dates,
                )
            )
        else:
            ext = lookup_external_hotel(hid)
            if ext:
                compared.append(ext)

    summary = build_price_comparison_summary(compared)
    all_enriched = [
        enrich_blissful_hotel(
            h, all_rooms, check_in=check_in, check_out=check_out, guests=guests
        )
        for h in all_hotels
    ]
    return render_template(
        "compare_hotels.html",
        hotels=compared,
        all_blissful_hotels=all_enriched,
        summary=summary,
        check_in=check_in,
        check_out=check_out,
        guests=guests,
    )


@app.route("/rooms")
def rooms():
    all_rooms = sorted(
        _all_rooms_normalized(),
        key=lambda r: (r.get("room_number", ""), r.get("price_per_night", 0)),
    )
    hotels = store.get_all("hotels")
    hotel_map = {h["hotel_id"]: h for h in hotels}

    hotel_id = request.args.get("hotel_id", "").strip()
    room_type = request.args.get("type", "").strip()
    guests = request.args.get("guests", type=int) or 1
    min_price = request.args.get("min_price", type=float)
    max_price = request.args.get("max_price", type=float)
    check_in = request.args.get("check_in", "").strip()
    check_out = request.args.get("check_out", "").strip()

    filtered_rooms = []
    for room in all_rooms:
        if hotel_id and room.get("hotel_id") != hotel_id:
            continue
        if room_type and room.get("room_type", "").lower() != room_type.lower():
            continue
        if room.get("capacity", 1) < guests:
            continue
        if min_price and room.get("price_per_night", 0) < min_price:
            continue
        if max_price and room.get("price_per_night", 0) > max_price:
            continue

        date_available = True
        availability_note = room.get("status", "available").capitalize()
        if check_in and check_out:
            ok, msg = is_room_available_for_dates(room["room_id"], check_in, check_out)
            date_available = ok
            availability_note = "Available for dates" if ok else msg

        parent_hotel = hotel_map.get(room.get("hotel_id"), {})
        room_copy = dict(room)
        room_copy["hotel_name"] = parent_hotel.get("name", "Blissful Abodes")
        room_copy["hotel_city"] = parent_hotel.get("city", "")
        room_copy["date_available"] = date_available
        room_copy["availability_note"] = availability_note
        filtered_rooms.append(room_copy)

    room_types = sorted({r.get("room_type", "Standard") for r in all_rooms})
    return render_template(
        "rooms.html",
        rooms=filtered_rooms,
        room_types=room_types,
        hotels=hotels,
        filters={
            "hotel_id": hotel_id,
            "type": room_type,
            "guests": guests,
            "min_price": min_price or "",
            "max_price": max_price or "",
            "check_in": check_in,
            "check_out": check_out,
        },
    )


@app.route("/book/<room_id>", methods=["GET", "POST"])
@login_required
def book_room(room_id):
    room = store.get_by_id("rooms", room_id)
    if not room:
        flash("Selected room was not found.", "danger")
        return redirect(url_for("rooms"))

    hotel_id = room.get("hotel_id") or "HTL-BA-BLR-01"
    hotel = store.get_by_id("hotels", hotel_id)
    sibling_rooms = [
        r
        for r in _all_rooms_normalized()
        if r.get("hotel_id") == hotel_id and r.get("status") != "maintenance"
    ]

    user = get_current_user()
    default_in = request.args.get("check_in") or (date.today() + timedelta(days=1)).isoformat()
    default_out = request.args.get("check_out") or (date.today() + timedelta(days=3)).isoformat()
    default_guests = request.args.get("guests", type=int) or min(2, room.get("capacity", 2))

    if request.method == "POST":
        chosen_room_id = request.form.get("room_id", room_id).strip() or room_id
        chosen_room = store.get_by_id("rooms", chosen_room_id)
        if not chosen_room:
            flash("Selected room was not found.", "danger")
            return redirect(url_for("rooms"))

        room = chosen_room
        hotel_id = room.get("hotel_id") or hotel_id
        hotel = store.get_by_id("hotels", hotel_id)

        check_in = request.form.get("check_in", "").strip()
        check_out = request.form.get("check_out", "").strip()
        guests_count = request.form.get("guests_count", type=int) or 1
        special_requests = request.form.get("special_requests", "").strip()

        if guests_count < 1 or guests_count > room.get("capacity", 2):
            flash(
                f"Guest count must be between 1 and {room.get('capacity', 2)} for this room.",
                "danger",
            )
            return render_template(
                "book.html",
                room=room,
                hotel=hotel,
                sibling_rooms=sibling_rooms,
                default_in=check_in,
                default_out=check_out,
                default_guests=guests_count,
            )

        ok, availability_msg = is_room_available_for_dates(room["room_id"], check_in, check_out)
        if not ok:
            flash(availability_msg, "danger")
            return render_template(
                "book.html",
                room=room,
                hotel=hotel,
                sibling_rooms=sibling_rooms,
                default_in=check_in,
                default_out=check_out,
                default_guests=guests_count,
            )

        nights = (date.fromisoformat(check_out) - date.fromisoformat(check_in)).days
        breakdown = calculate_booking_breakdown(
            nightly_rate=room.get("price_per_night", 0),
            nights=nights,
            gst_rate=hotel.get("gst_rate") if hotel else None,
            discount_pct=hotel.get("discount_pct", 0) if hotel else 0,
            discount_label=hotel.get("discount_label", "") if hotel else "",
            additional_charges=hotel.get("additional_charges", 0) if hotel else 0,
            additional_charges_detail=(
                hotel.get("additional_charges_detail", "") if hotel else ""
            ),
        )
        total_price = breakdown["final_amount"]
        booking_id = f"BK-{uuid.uuid4().hex[:6].upper()}"
        hotel_name = hotel["name"] if hotel else "Blissful Abodes"

        sns_subject = f"Blissful Abodes Booking Confirmed: {booking_id}"
        sns_body = (
            f"Dear {user['full_name']},\n\n"
            f"Thank you for choosing Blissful Abodes!\n"
            f"Your reservation is confirmed:\n"
            f"  Booking ID        : {booking_id}\n"
            f"  Property          : {hotel_name}\n"
            f"  Room              : Room {room['room_number']} - {room['title']}\n"
            f"  Check-in          : {check_in}\n"
            f"  Check-out         : {check_out} ({nights} night(s))\n"
            f"  Guests            : {guests_count}\n"
            f"  Subtotal          : {format_inr_exact(breakdown['subtotal'])}\n"
            f"  GST ({breakdown['gst_rate']}%)       : {format_inr_exact(breakdown['gst_amount'])}\n"
            f"  Additional Charges: {format_inr_exact(breakdown['additional_charges'])}\n"
            f"  Discount          : -{format_inr_exact(breakdown['discount_amount'])}\n"
            f"  Final Payable     : {format_inr_exact(total_price)} (INR)\n\n"
            f"Guest Email: {user['email']}\n"
            f"Special Requests: {special_requests or 'None'}\n\n"
            f"We look forward to welcoming you!\n"
            f"- Blissful Abodes Cloud Concierge"
        )
        sns_sent, sns_detail = send_sns_notification(
            sns_subject, sns_body, event_type="BOOKING_CONFIRMED"
        )

        booking = {
            "booking_id": booking_id,
            "user_id": user["user_id"],
            "guest_name": user["full_name"],
            "guest_email": user["email"],
            "hotel_id": hotel_id,
            "hotel_name": hotel_name,
            "room_id": room["room_id"],
            "room_number": room["room_number"],
            "room_title": room["title"],
            "check_in": check_in,
            "check_out": check_out,
            "nights": nights,
            "guests_count": guests_count,
            "nightly_rate": breakdown["nightly_rate"],
            "subtotal": breakdown["subtotal"],
            "gst_rate": breakdown["gst_rate"],
            "gst_amount": breakdown["gst_amount"],
            "additional_charges": breakdown["additional_charges"],
            "additional_charges_detail": breakdown["additional_charges_detail"],
            "discount_amount": breakdown["discount_amount"],
            "discount_label": breakdown["discount_label"],
            "total_price": total_price,
            "currency": "INR",
            "special_requests": special_requests,
            "status": "confirmed",
            "notification_sent": sns_sent,
            "notification_detail": sns_detail,
            "created_at": _now_iso(),
        }
        store.put("bookings", booking)

        log_audit(
            user["user_id"],
            user["role"],
            "CREATE_BOOKING",
            booking_id,
            f"Booked {hotel_name} Room {room['room_number']} ({check_in} to {check_out}) for {format_inr_exact(total_price)}",
        )

        if sns_sent:
            flash(
                f"Booking {booking_id} confirmed! Automated AWS SNS confirmation dispatched.",
                "success",
            )
        else:
            flash(
                f"Booking {booking_id} confirmed for {format_inr_exact(total_price)}! ({sns_detail})",
                "success",
            )
        return redirect(url_for("booking_invoice", booking_id=booking_id, confirmed=1))

    return render_template(
        "book.html",
        room=room,
        hotel=hotel,
        sibling_rooms=sibling_rooms,
        default_in=default_in,
        default_out=default_out,
        default_guests=default_guests,
    )


@app.route("/booking/<booking_id>/invoice")
@login_required
def booking_invoice(booking_id):
    """Display booking confirmation & printable INR GST tax invoice."""
    user = get_current_user()
    booking = store.get_by_id("bookings", booking_id)
    if not booking:
        flash("Booking invoice not found.", "danger")
        return redirect(url_for("guest_dashboard"))

    is_owner = booking.get("user_id") == user["user_id"]
    is_privileged = user.get("role") in ("staff", "admin")
    if not is_owner and not is_privileged:
        flash("You do not have permission to view this invoice.", "danger")
        return redirect(url_for("guest_dashboard"))

    hotel = store.get_by_id("hotels", booking.get("hotel_id") or "HTL-BA-BLR-01")
    room = store.get_by_id("rooms", booking.get("room_id"))
    # Backfill breakdown for any legacy bookings missing granular tax fields
    if "subtotal" not in booking:
        nights = max(1, int(booking.get("nights") or 1))
        nightly = float(booking.get("total_price", 0)) / nights
        booking["nightly_rate"] = round(nightly, 2)
        booking["subtotal"] = round(float(booking.get("total_price", 0)), 2)
        booking["gst_rate"] = 0.0
        booking["gst_amount"] = 0.0
        booking["additional_charges"] = 0.0
        booking["discount_amount"] = 0.0
        booking["currency"] = "INR"

    return render_template(
        "invoice.html",
        booking=booking,
        hotel=hotel,
        room=room,
        just_confirmed=request.args.get("confirmed") == "1",
    )


@app.route("/register", methods=["GET", "POST"])
def register():
    if get_current_user():
        return redirect(url_for("index"))

    if request.method == "POST":
        full_name = request.form.get("full_name", "").strip()
        email = request.form.get("email", "").strip().lower()
        phone = request.form.get("phone", "").strip()
        password = request.form.get("password", "")
        confirm_password = request.form.get("confirm_password", "")

        if not full_name or not email or not password:
            flash("Full name, email, and password are required.", "danger")
            return render_template("register.html")

        if len(password) < 6:
            flash("Password must be at least 6 characters long.", "danger")
            return render_template("register.html")

        if password != confirm_password:
            flash("Passwords do not match.", "danger")
            return render_template("register.html")

        if find_user_by_email(email):
            flash("An account with this email already exists.", "warning")
            return render_template("register.html")

        user_id = f"USR-{uuid.uuid4().hex[:8].upper()}"
        new_user = {
            "user_id": user_id,
            "full_name": full_name,
            "email": email,
            "phone": phone or "Not provided",
            "password_hash": generate_password_hash(password),
            "role": "guest",
            "is_active": True,
            "created_at": _now_iso(),
        }
        store.put("users", new_user)
        subscribe_email_to_sns(email)
        log_audit(user_id, "guest", "REGISTER_GUEST", user_id, f"Registered {email}")

        session["user_id"] = user_id
        flash("Welcome to Blissful Abodes! Your guest account is ready.", "success")
        return redirect(url_for("guest_dashboard"))

    return render_template("register.html")


@app.route("/login", methods=["GET", "POST"])
def login():
    if get_current_user():
        return redirect(url_for("index"))

    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        next_url = request.args.get("next") or request.form.get("next")

        user = find_user_by_email(email)
        if not user or not check_password_hash(user["password_hash"], password):
            flash("Invalid email or password.", "danger")
            return render_template("login.html")

        if not user.get("is_active", True):
            flash("Your account has been deactivated. Contact an administrator.", "danger")
            return render_template("login.html")

        session["user_id"] = user["user_id"]
        log_audit(
            user["user_id"], user["role"], "USER_LOGIN", user["user_id"], f"Signed in as {email}"
        )
        flash(f"Welcome back, {user['full_name']}!", "success")

        if next_url and next_url.startswith("/"):
            return redirect(next_url)

        if user["role"] == "admin":
            return redirect(url_for("admin_dashboard"))
        if user["role"] == "staff":
            return redirect(url_for("staff_dashboard"))
        return redirect(url_for("guest_dashboard"))

    return render_template("login.html")


@app.route("/logout")
def logout():
    session.clear()
    flash("You have been signed out.", "info")
    return redirect(url_for("index"))


# ---------------------------------------------------------------------------
# Guest Dashboard & Booking Cancellation
# ---------------------------------------------------------------------------


@app.route("/guest/dashboard")
@login_required
def guest_dashboard():
    user = get_current_user()
    all_bookings = store.get_all("bookings")
    my_bookings = sorted(
        [b for b in all_bookings if b.get("user_id") == user["user_id"]],
        key=lambda b: b.get("created_at", ""),
        reverse=True,
    )
    active_bookings = [
        b for b in my_bookings if b.get("status") in ("confirmed", "checked_in")
    ]
    total_spent = sum(
        float(b.get("total_price", 0))
        for b in my_bookings
        if b.get("status") != "cancelled"
    )
    return render_template(
        "guest_dashboard.html",
        bookings=my_bookings,
        active_count=len(active_bookings),
        total_spent=total_spent,
    )


@app.route("/booking/<booking_id>/cancel", methods=["POST"])
@login_required
def cancel_booking(booking_id):
    user = get_current_user()
    booking = store.get_by_id("bookings", booking_id)
    if not booking:
        flash("Booking not found.", "danger")
        return redirect(url_for("guest_dashboard"))

    is_owner = booking.get("user_id") == user["user_id"]
    is_privileged = user.get("role") in ("staff", "admin")
    if not is_owner and not is_privileged:
        flash("You do not have permission to cancel this reservation.", "danger")
        return redirect(url_for("guest_dashboard"))

    if booking.get("status") in ("cancelled", "checked_out"):
        flash("This reservation can no longer be cancelled.", "warning")
        return redirect(request.referrer or url_for("guest_dashboard"))

    was_checked_in = booking.get("status") == "checked_in"
    booking["status"] = "cancelled"
    store.put("bookings", booking)

    if was_checked_in:
        room = store.get_by_id("rooms", booking["room_id"])
        if room:
            room["status"] = "available"
            store.put("rooms", room)

    send_sns_notification(
        f"Blissful Abodes Booking Cancelled: {booking_id}",
        (
            f"Reservation {booking_id} for Room {booking['room_number']} "
            f"({booking['check_in']} to {booking['check_out']}) has been cancelled "
            f"by {user['full_name']} ({user['role']})."
        ),
        event_type="BOOKING_CANCELLED",
    )
    log_audit(
        user["user_id"],
        user["role"],
        "CANCEL_BOOKING",
        booking_id,
        f"Cancelled booking for Room {booking['room_number']}",
    )

    flash(f"Reservation {booking_id} has been cancelled.", "info")
    if user["role"] == "staff":
        return redirect(url_for("staff_dashboard"))
    if user["role"] == "admin":
        return redirect(url_for("admin_dashboard"))
    return redirect(url_for("guest_dashboard"))


# ---------------------------------------------------------------------------
# Staff Dashboard (Real-Time Room Availability & Check-In/Out)
# ---------------------------------------------------------------------------


@app.route("/staff/dashboard")
@roles_required("staff", "admin")
def staff_dashboard():
    rooms = sorted(_all_rooms_normalized(), key=lambda r: r.get("room_number", ""))
    bookings = sorted(
        store.get_all("bookings"),
        key=lambda b: b.get("check_in", ""),
    )

    status_counts = {
        "available": sum(1 for r in rooms if r.get("status") == "available"),
        "occupied": sum(1 for r in rooms if r.get("status") == "occupied"),
        "cleaning": sum(1 for r in rooms if r.get("status") == "cleaning"),
        "maintenance": sum(1 for r in rooms if r.get("status") == "maintenance"),
    }

    return render_template(
        "staff_dashboard.html",
        rooms=rooms,
        bookings=bookings,
        status_counts=status_counts,
    )


@app.route("/staff/room/<room_id>/status", methods=["POST"])
@roles_required("staff", "admin")
def update_room_status(room_id):
    user = get_current_user()
    room = store.get_by_id("rooms", room_id)
    new_status = request.form.get("status", "").strip().lower()
    valid_statuses = ("available", "occupied", "cleaning", "maintenance")

    if not room or new_status not in valid_statuses:
        flash("Invalid room or status value.", "danger")
        return redirect(url_for("staff_dashboard"))

    old_status = room.get("status")
    room["status"] = new_status
    store.put("rooms", room)

    log_audit(
        user["user_id"],
        user["role"],
        "UPDATE_ROOM_STATUS",
        room_id,
        f"Room {room['room_number']} changed from {old_status} to {new_status}",
    )
    flash(f"Room {room['room_number']} marked as {new_status.capitalize()}.", "success")
    return redirect(url_for("staff_dashboard"))


@app.route("/staff/booking/<booking_id>/status", methods=["POST"])
@roles_required("staff", "admin")
def update_booking_status(booking_id):
    user = get_current_user()
    booking = store.get_by_id("bookings", booking_id)
    action = request.form.get("action", "").strip()

    if not booking or action not in ("check_in", "check_out"):
        flash("Invalid booking action.", "danger")
        return redirect(url_for("staff_dashboard"))

    room = store.get_by_id("rooms", booking["room_id"])
    if action == "check_in":
        booking["status"] = "checked_in"
        if room:
            room["status"] = "occupied"
            store.put("rooms", room)
        msg = f"Guest {booking['guest_name']} checked into Room {booking['room_number']}."
    else:
        booking["status"] = "checked_out"
        if room:
            room["status"] = "cleaning"
            store.put("rooms", room)
        msg = f"Guest {booking['guest_name']} checked out. Room {booking['room_number']} marked for cleaning."

    store.put("bookings", booking)
    send_sns_notification(
        f"Blissful Abodes Stay Update: {booking_id}",
        msg,
        event_type="STAY_STATUS_UPDATE",
    )
    log_audit(user["user_id"], user["role"], action.upper(), booking_id, msg)
    flash(msg, "success")
    return redirect(url_for("staff_dashboard"))


# ---------------------------------------------------------------------------
# Administrator Dashboard (System Analytics, User Management, Room CRUD, AWS)
# ---------------------------------------------------------------------------


@app.route("/admin/dashboard")
@roles_required("admin")
def admin_dashboard():
    users = sorted(store.get_all("users"), key=lambda u: u.get("role", ""))
    hotels = sorted(store.get_all("hotels"), key=lambda h: h.get("name", ""))
    rooms = sorted(_all_rooms_normalized(), key=lambda r: r.get("room_number", ""))
    bookings = sorted(
        store.get_all("bookings"),
        key=lambda b: b.get("created_at", ""),
        reverse=True,
    )
    logs = sorted(
        store.get_all("logs"), key=lambda l: l.get("timestamp", ""), reverse=True
    )[:15]

    non_cancelled = [b for b in bookings if b.get("status") != "cancelled"]
    total_revenue = sum(float(b.get("total_price", 0)) for b in non_cancelled)
    occupied_or_booked = sum(1 for r in rooms if r.get("status") in ("occupied",))
    occupancy_rate = round((occupied_or_booked / len(rooms)) * 100, 1) if rooms else 0.0

    room_map = {r["room_id"]: r for r in rooms}
    revenue_by_type = {}
    for bk in non_cancelled:
        rm = room_map.get(bk.get("room_id"), {})
        rtype = rm.get("room_type", "Other")
        revenue_by_type[rtype] = revenue_by_type.get(rtype, 0.0) + float(
            bk.get("total_price", 0)
        )

    analytics = {
        "total_users": len(users),
        "total_hotels": len(hotels),
        "total_rooms": len(rooms),
        "total_bookings": len(bookings),
        "active_bookings": sum(
            1 for b in bookings if b.get("status") in ("confirmed", "checked_in")
        ),
        "total_revenue": round(total_revenue, 2),
        "occupancy_rate": occupancy_rate,
        "revenue_by_type": revenue_by_type,
    }

    return render_template(
        "admin_dashboard.html",
        users=users,
        hotels=hotels,
        rooms=rooms,
        bookings=bookings,
        logs=logs,
        analytics=analytics,
        aws_health=get_aws_health_report(),
    )


@app.route("/admin/users/<user_id>/update", methods=["POST"])
@roles_required("admin")
def admin_update_user(user_id):
    admin_user = get_current_user()
    target = store.get_by_id("users", user_id)
    if not target:
        flash("User not found.", "danger")
        return redirect(url_for("admin_dashboard"))

    new_role = request.form.get("role", target.get("role"))
    is_active = request.form.get("is_active") == "true"

    if new_role not in ("guest", "staff", "admin"):
        flash("Invalid role specified.", "danger")
        return redirect(url_for("admin_dashboard"))

    if target["user_id"] == admin_user["user_id"] and (
        new_role != "admin" or not is_active
    ):
        flash("You cannot demote or deactivate your own active admin session.", "warning")
        return redirect(url_for("admin_dashboard"))

    target["role"] = new_role
    target["is_active"] = is_active
    store.put("users", target)

    log_audit(
        admin_user["user_id"],
        "admin",
        "UPDATE_USER_ACCESS",
        user_id,
        f"Updated {target['email']} -> role={new_role}, active={is_active}",
    )
    flash(f"Updated permissions for {target['full_name']}.", "success")
    return redirect(url_for("admin_dashboard"))


@app.route("/admin/rooms/add", methods=["POST"])
@roles_required("admin")
def admin_add_room():
    admin_user = get_current_user()
    hotel_id = request.form.get("hotel_id", "HTL-BA-BLR-01").strip() or "HTL-BA-BLR-01"
    room_number = request.form.get("room_number", "").strip()
    title = request.form.get("title", "").strip()
    room_type = request.form.get("room_type", "Standard").strip()
    price = request.form.get("price_per_night", type=float)
    capacity = request.form.get("capacity", type=int) or 2
    bed_type = request.form.get("bed_type", "1 King Bed").strip()
    ac_available = request.form.get("ac_available", "true") == "true"
    amenities_raw = request.form.get("amenities", "")
    description = request.form.get("description", "").strip()
    image_url = request.form.get("image_url", "").strip()

    if not room_number or not title or not price or price <= 0:
        flash("Room number, title, and a positive nightly INR rate are required.", "danger")
        return redirect(url_for("admin_dashboard"))

    room_id = f"RM-{room_number.upper()}"
    if store.get_by_id("rooms", room_id):
        flash(f"Room {room_number} already exists.", "warning")
        return redirect(url_for("admin_dashboard"))

    amenities = [a.strip() for a in amenities_raw.split(",") if a.strip()]
    if not amenities:
        amenities = ["Free High-Speed Wi-Fi", "AC" if ac_available else "Ceiling Fan", "Smart TV"]

    if not image_url:
        image_url = "https://images.unsplash.com/photo-1611892440504-42a792e24d32?auto=format&fit=crop&w=900&q=80"

    room = {
        "room_id": room_id,
        "hotel_id": hotel_id,
        "room_number": room_number,
        "title": title,
        "room_type": room_type,
        "price_per_night": round(price, 2),
        "capacity": capacity,
        "bed_type": bed_type,
        "ac_available": ac_available,
        "amenities": amenities,
        "description": description or "Newly added cloud-managed Blissful Abodes suite.",
        "image_url": image_url,
        "status": "available",
        "created_at": _now_iso(),
    }
    store.put("rooms", room)
    log_audit(
        admin_user["user_id"],
        "admin",
        "ADD_ROOM",
        room_id,
        f"Added Room {room_number} ({title}) at {format_inr(price)}/night",
    )
    flash(f"Room {room_number} ({title}) added to inventory at {format_inr(price)}/night.", "success")
    return redirect(url_for("admin_dashboard"))


@app.route("/admin/rooms/<room_id>/delete", methods=["POST"])
@roles_required("admin")
def admin_delete_room(room_id):
    admin_user = get_current_user()
    room = store.get_by_id("rooms", room_id)
    if not room:
        flash("Room not found.", "danger")
        return redirect(url_for("admin_dashboard"))

    active_for_room = [
        b
        for b in store.get_all("bookings")
        if b.get("room_id") == room_id and b.get("status") in ("confirmed", "checked_in")
    ]
    if active_for_room:
        flash(
            f"Cannot delete Room {room['room_number']} while it has active reservations.",
            "warning",
        )
        return redirect(url_for("admin_dashboard"))

    store.delete("rooms", room_id)
    log_audit(
        admin_user["user_id"],
        "admin",
        "DELETE_ROOM",
        room_id,
        f"Deleted Room {room['room_number']}",
    )
    flash(f"Room {room['room_number']} removed.", "info")
    return redirect(url_for("admin_dashboard"))


# ---------------------------------------------------------------------------
# JSON API & EC2 Load Balancer Health Endpoint
# ---------------------------------------------------------------------------


@app.route("/api/rooms/availability")
def api_rooms_availability():
    rooms = _all_rooms_normalized()
    return jsonify(
        {
            "storage_mode": store.mode,
            "currency": "INR",
            "count": len(rooms),
            "rooms": [
                {
                    "room_id": r["room_id"],
                    "hotel_id": r["hotel_id"],
                    "room_number": r["room_number"],
                    "title": r["title"],
                    "status": r["status"],
                    "price_per_night": r["price_per_night"],
                    "price_inr": format_inr(r["price_per_night"]),
                }
                for r in rooms
            ],
        }
    )


@app.route("/health")
def health():
    return jsonify(
        {
            "status": "healthy",
            "service": "blissful-abodes",
            "currency": "INR",
            "storage_mode": store.mode,
            "aws_region": AWS_REGION,
            "timestamp": _now_iso(),
        }
    )


# Ensure starter data exists whether launched via `python app.py` or Gunicorn
seed_initial_data()

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    debug_mode = os.environ.get("FLASK_DEBUG", "true").lower() == "true"
    app.run(host="0.0.0.0", port=port, debug=debug_mode)
