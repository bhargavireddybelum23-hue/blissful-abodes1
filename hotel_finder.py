"""
Location-Based Nearby Hotel Finder, Price Comparison & Recommendation Engine
----------------------------------------------------------------------------
Discovers real nearby hotels around any user-specified city, locality,
landmark, PIN code, or GPS coordinates using:
  1. Blissful Abodes DynamoDB Inventory (100% directly bookable in INR)
  2. Google Places API (New) & Google Geocoding API (when GOOGLE_MAPS_API_KEY
     or GOOGLE_PLACES_API_KEY is configured)
  3. OpenStreetMap Nominatim + Overpass API (legitimate open-data fallback)

Strict authenticity rules:
  - Never invents fake hotel names, prices, ratings, or reviews.
  - Clearly distinguishes Blissful Abodes bookable hotels from external listings.
  - Tracks and displays when prices and availability were last updated.
"""

from datetime import datetime, timedelta, timezone
import json
import math
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request

from pricing import calculate_booking_breakdown

IST = timezone(timedelta(hours=5, minutes=30))
_SEARCH_CACHE = {}
_GEOCODE_CACHE = {}
_EXTERNAL_BY_ID = {}


def get_google_api_key():
    """Return configured Google Maps / Places API key from environment."""
    return (
        os.environ.get("GOOGLE_PLACES_API_KEY", "").strip()
        or os.environ.get("GOOGLE_MAPS_API_KEY", "").strip()
    )


def get_google_maps_browser_key():
    """Return configured Google Maps JS API key for frontend map rendering."""
    return (
        os.environ.get("GOOGLE_MAPS_API_KEY", "").strip()
        or os.environ.get("GOOGLE_PLACES_API_KEY", "").strip()
    )


def get_cache_ttl():
    try:
        return max(30, int(os.environ.get("HOTEL_CACHE_TTL_SECONDS", "300")))
    except ValueError:
        return 300


def format_ist_timestamp(iso_str=None):
    """Format an ISO timestamp or current UTC time into readable IST string."""
    dt = None
    if iso_str:
        try:
            dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
        except ValueError:
            dt = None
    if dt is None:
        dt = datetime.now(timezone.utc)
    return dt.astimezone(IST).strftime("%d %b %Y, %I:%M %p IST")


def haversine_km(lat1, lng1, lat2, lng2):
    """Great-circle distance between two lat/lng points in kilometres."""
    r = 6371.0
    phi1 = math.radians(float(lat1))
    phi2 = math.radians(float(lat2))
    d_phi = math.radians(float(lat2) - float(lat1))
    d_lambda = math.radians(float(lng2) - float(lng1))
    a = (
        math.sin(d_phi / 2.0) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(d_lambda / 2.0) ** 2
    )
    return round(2.0 * r * math.atan2(math.sqrt(a), math.sqrt(1.0 - a)), 2)


def _http_json(url, method="GET", headers=None, payload=None, timeout=10):
    """Perform an HTTP request with stdlib urllib and return parsed JSON."""
    req_headers = {"User-Agent": "BlissfulAbodesHotelFinder/2.0 (support@blissfulabodes.com)"}
    if headers:
        req_headers.update(headers)
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8")
        return json.loads(raw)


def _match_local_hotel_location(query, hotels):
    """
    If live geocoding APIs are unreachable (e.g. offline environment), check if
    the query matches a real stored Blissful Abodes city, area, or PIN code.
    """
    q = (query or "").strip().lower()
    if not q:
        return None
    for h in hotels:
        tokens = [
            str(h.get("pincode", "")).lower(),
            str(h.get("city", "")).lower(),
            str(h.get("area", "")).lower(),
            str(h.get("name", "")).lower(),
        ]
        if any(tok and (q in tok or tok in q) for tok in tokens):
            return {
                "lat": float(h["lat"]),
                "lng": float(h["lng"]),
                "formatted_address": f"{h.get('area', '')}, {h.get('city', '')}, {h.get('state', '')} {h.get('pincode', '')}".strip(", "),
                "city": h.get("city", ""),
                "pincode": h.get("pincode", ""),
                "provider": "inventory_index",
            }
    return None


def geocode_location(query, fallback_hotels=None):
    """
    Geocode a city, area, locality, landmark, or PIN code into coordinates.
    Returns (location_dict, error_message).
    """
    clean_query = (query or "").strip()
    if not clean_query:
        return None, "Please enter a city, locality, landmark, or PIN code."

    cache_key = clean_query.lower()
    cached = _GEOCODE_CACHE.get(cache_key)
    if cached and (time.time() - cached["ts"]) < get_cache_ttl() * 4:
        return cached["data"], None

    api_key = get_google_api_key()
    errors = []

    if api_key:
        try:
            params = urllib.parse.urlencode({"address": clean_query, "key": api_key})
            data = _http_json(
                f"https://maps.googleapis.com/maps/api/geocode/json?{params}", timeout=8
            )
            if data.get("status") == "OK" and data.get("results"):
                top = data["results"][0]
                loc = top["geometry"]["location"]
                result = {
                    "lat": float(loc["lat"]),
                    "lng": float(loc["lng"]),
                    "formatted_address": top.get("formatted_address", clean_query),
                    "provider": "google_geocoding",
                }
                _GEOCODE_CACHE[cache_key] = {"ts": time.time(), "data": result}
                return result, None
            if data.get("status") == "ZERO_RESULTS":
                return None, f"No location matched '{clean_query}'. Try adding a city or state name."
            errors.append(f"Google Geocoding: {data.get('status')} {data.get('error_message', '')}".strip())
        except Exception as exc:
            errors.append(f"Google Geocoding failed: {exc}")

    # OpenStreetMap Nominatim legitimate geocoding fallback
    try:
        is_indian_pin = bool(re.fullmatch(r"\d{6}", clean_query))
        if is_indian_pin:
            params = urllib.parse.urlencode(
                {
                    "postalcode": clean_query,
                    "countrycodes": "in",
                    "format": "jsonv2",
                    "addressdetails": 1,
                    "limit": 1,
                }
            )
        else:
            params = urllib.parse.urlencode(
                {
                    "q": clean_query,
                    "format": "jsonv2",
                    "addressdetails": 1,
                    "limit": 1,
                }
            )
        results = _http_json(
            f"https://nominatim.openstreetmap.org/search?{params}", timeout=8
        )
        # If PIN search with countrycodes returned empty, try free-text query
        if not results and is_indian_pin:
            params2 = urllib.parse.urlencode(
                {"q": f"{clean_query}, India", "format": "jsonv2", "addressdetails": 1, "limit": 1}
            )
            results = _http_json(
                f"https://nominatim.openstreetmap.org/search?{params2}", timeout=8
            )
        if results:
            top = results[0]
            result = {
                "lat": float(top["lat"]),
                "lng": float(top["lon"]),
                "formatted_address": top.get("display_name", clean_query),
                "provider": "nominatim",
            }
            _GEOCODE_CACHE[cache_key] = {"ts": time.time(), "data": result}
            return result, None
        return None, f"Could not find location '{clean_query}'. Please check spelling or try a nearby city/PIN code."
    except Exception as exc:
        errors.append(f"OpenStreetMap Nominatim unavailable: {exc}")

    if fallback_hotels:
        local_match = _match_local_hotel_location(clean_query, fallback_hotels)
        if local_match:
            return local_match, (
                "Live geocoding service is currently unreachable; matched coordinates from Blissful Abodes property directory."
            )

    return None, " ; ".join(errors) if errors else "Unable to geocode the entered location."


def reverse_geocode(lat, lng):
    """Resolve user GPS coordinates to a readable locality/city label."""
    api_key = get_google_api_key()
    if api_key:
        try:
            params = urllib.parse.urlencode({"latlng": f"{lat},{lng}", "key": api_key})
            data = _http_json(
                f"https://maps.googleapis.com/maps/api/geocode/json?{params}", timeout=8
            )
            if data.get("status") == "OK" and data.get("results"):
                return {
                    "lat": float(lat),
                    "lng": float(lng),
                    "formatted_address": data["results"][0].get("formatted_address"),
                    "provider": "google_geocoding",
                }
        except Exception:
            pass

    try:
        params = urllib.parse.urlencode(
            {"lat": lat, "lon": lng, "format": "jsonv2", "addressdetails": 1}
        )
        data = _http_json(
            f"https://nominatim.openstreetmap.org/reverse?{params}", timeout=8
        )
        if data and data.get("display_name"):
            return {
                "lat": float(lat),
                "lng": float(lng),
                "formatted_address": data["display_name"],
                "provider": "nominatim",
            }
    except Exception:
        pass

    return {
        "lat": float(lat),
        "lng": float(lng),
        "formatted_address": f"Current Location ({float(lat):.4f}, {float(lng):.4f})",
        "provider": "gps_coordinates",
    }


def _map_google_price_level(level):
    mapping = {
        "PRICE_LEVEL_FREE": "Budget / Free",
        "PRICE_LEVEL_INEXPENSIVE": "Budget Tier (Google)",
        "PRICE_LEVEL_MODERATE": "Mid-Range Tier (Google)",
        "PRICE_LEVEL_EXPENSIVE": "Upscale Tier (Google)",
        "PRICE_LEVEL_VERY_EXPENSIVE": "Luxury Tier (Google)",
    }
    return mapping.get(level, "")


def _infer_category_from_google(types_list, price_level):
    types_set = set(types_list or [])
    if "resort_hotel" in types_set:
        return "Resort"
    if "hostel" in types_set or price_level == "PRICE_LEVEL_INEXPENSIVE":
        return "Budget"
    if "bed_and_breakfast" in types_set or "guest_house" in types_set:
        return "Boutique"
    if price_level in ("PRICE_LEVEL_EXPENSIVE", "PRICE_LEVEL_VERY_EXPENSIVE"):
        return "Luxury"
    return "Hotel"


def _fetch_google_places_hotels(lat, lng, radius_km, api_key):
    """Fetch real nearby hotels using Google Places API (New)."""
    url = "https://places.googleapis.com/v1/places:searchNearby"
    field_mask = ",".join(
        [
            "places.id",
            "places.displayName",
            "places.formattedAddress",
            "places.shortFormattedAddress",
            "places.location",
            "places.rating",
            "places.userRatingCount",
            "places.priceLevel",
            "places.photos",
            "places.nationalPhoneNumber",
            "places.internationalPhoneNumber",
            "places.websiteUri",
            "places.googleMapsUri",
            "places.types",
            "places.editorialSummary",
            "places.reviews",
        ]
    )
    payload = {
        "includedTypes": [
            "hotel",
            "lodging",
            "resort_hotel",
            "bed_and_breakfast",
            "motel",
            "hostel",
        ],
        "maxResultCount": 20,
        "locationRestriction": {
            "circle": {
                "center": {"latitude": float(lat), "longitude": float(lng)},
                "radius": float(min(max(radius_km, 1), 50) * 1000.0),
            }
        },
    }
    data = _http_json(
        url,
        method="POST",
        headers={"X-Goog-Api-Key": api_key, "X-Goog-FieldMask": field_mask},
        payload=payload,
        timeout=12,
    )
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    places = data.get("places", [])
    results = []
    for p in places:
        loc = p.get("location", {})
        if "latitude" not in loc or "longitude" not in loc:
            continue
        p_lat = float(loc["latitude"])
        p_lng = float(loc["longitude"])
        dist = haversine_km(lat, lng, p_lat, p_lng)
        if dist > radius_km + 0.3:
            continue

        name = (p.get("displayName") or {}).get("text", "").strip()
        if not name:
            continue

        photos = []
        for ph in (p.get("photos") or [])[:4]:
            photo_name = ph.get("name")
            if photo_name:
                photos.append(
                    "/api/places/photo?" + urllib.parse.urlencode({"name": photo_name})
                )

        reviews = []
        for idx, rev in enumerate((p.get("reviews") or [])[:5]):
            author = (rev.get("authorAttribution") or {}).get("displayName") or "Verified Google Reviewer"
            text_obj = rev.get("text") or rev.get("originalText") or {}
            reviews.append(
                {
                    "review_id": f"G-REV-{idx}",
                    "guest_name": author,
                    "rating": rev.get("rating"),
                    "title": rev.get("relativePublishTimeDescription") or "Google Review",
                    "comment": text_obj.get("text", ""),
                    "created_at": rev.get("publishTime", now_iso),
                    "verified_stay": False,
                }
            )

        price_level = p.get("priceLevel", "")
        types_list = p.get("types") or []
        summary = (p.get("editorialSummary") or {}).get("text", "")
        results.append(
            {
                "hotel_id": f"EXT-GP-{p.get('id')}",
                "external_place_id": p.get("id"),
                "source": "google_places",
                "source_label": "External Live Listing (Google Places)",
                "is_blissful_abodes": False,
                "is_bookable": False,
                "name": name,
                "category": _infer_category_from_google(types_list, price_level),
                "address": p.get("formattedAddress") or p.get("shortFormattedAddress") or "Address on map",
                "city": "",
                "area": p.get("shortFormattedAddress") or "",
                "pincode": "",
                "lat": p_lat,
                "lng": p_lng,
                "distance_km": dist,
                "photos": photos,
                "star_rating": float(p["rating"]) if p.get("rating") is not None else None,
                "review_count": int(p.get("userRatingCount") or 0),
                "reviews": reviews,
                "available_room_types": [],
                "available_rooms_count": None,
                "rooms": [],
                "check_in_time": "As per property policy",
                "check_out_time": "As per property policy",
                "contact_phone": p.get("internationalPhoneNumber") or p.get("nationalPhoneNumber") or "",
                "contact_email": "",
                "website": p.get("websiteUri") or "",
                "google_maps_uri": p.get("googleMapsUri")
                or f"https://www.google.com/maps/search/?api=1&query={p_lat},{p_lng}",
                "ac_type": "Unknown",
                "free_wifi": None,
                "free_breakfast": None,
                "swimming_pool": None,
                "parking": None,
                "restaurant": "restaurant" in types_list,
                "family_friendly": None,
                "couple_friendly": None,
                "facilities": [
                    f for f in (["Restaurant"] if "restaurant" in types_list else [])
                ],
                "description": summary or "Live external hospitality listing retrieved from Google Places.",
                "price_per_night": None,
                "highest_price_per_night": None,
                "price_level": price_level,
                "price_level_label": _map_google_price_level(price_level),
                "subtotal": None,
                "gst_rate": None,
                "gst_amount": None,
                "additional_charges": None,
                "additional_charges_detail": "",
                "discount_amount": None,
                "discount_pct": None,
                "discount_label": "",
                "total_price": None,
                "currency": "INR",
                "price_updated_at": now_iso,
                "price_updated_display": format_ist_timestamp(now_iso),
            }
        )
    return results


def _osm_bool(val, truthy_values=("yes", "true", "wlan", "wifi", "free", "surface", "underground", "multi-storey")):
    if not val:
        return None
    v = str(val).strip().lower()
    if v in ("no", "false", "none"):
        return False
    if v in truthy_values or v.startswith("yes"):
        return True
    return None


def _build_osm_address(tags):
    parts = [
        tags.get("addr:full"),
        " ".join(x for x in [tags.get("addr:housenumber"), tags.get("addr:street")] if x).strip(),
        tags.get("addr:suburb") or tags.get("addr:neighbourhood") or tags.get("addr:locality"),
        tags.get("addr:city") or tags.get("addr:town") or tags.get("addr:village"),
        tags.get("addr:state"),
        tags.get("addr:postcode"),
    ]
    cleaned = []
    for part in parts:
        if part and part not in cleaned:
            cleaned.append(part)
    return ", ".join(cleaned)


def _fetch_osm_overpass_hotels(lat, lng, radius_km):
    """Fetch real nearby hotels using OpenStreetMap Overpass API."""
    radius_m = int(min(max(float(radius_km), 1.0), 25.0) * 1000)
    query = (
        f'[out:json][timeout:12];'
        f'('
        f'node["tourism"~"^(hotel|guest_house|resort|hostel|motel|apartment)$"](around:{radius_m},{lat},{lng});'
        f'way["tourism"~"^(hotel|guest_house|resort|hostel|motel|apartment)$"](around:{radius_m},{lat},{lng});'
        f');'
        f'out center 45;'
    )
    encoded = urllib.parse.urlencode({"data": query}).encode("utf-8")
    req = urllib.request.Request(
        "https://overpass-api.de/api/interpreter",
        data=encoded,
        headers={
            "User-Agent": "BlissfulAbodesHotelFinder/2.0 (support@blissfulabodes.com)",
            "Content-Type": "application/x-www-form-urlencoded",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=12) as resp:
        data = json.loads(resp.read().decode("utf-8"))

    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    results = []
    seen_names = set()
    for el in data.get("elements", []):
        tags = el.get("tags") or {}
        name = (tags.get("name") or tags.get("name:en") or "").strip()
        if not name:
            continue
        norm_name = name.lower()
        if norm_name in seen_names:
            continue

        e_lat = el.get("lat") or (el.get("center") or {}).get("lat")
        e_lng = el.get("lon") or (el.get("center") or {}).get("lon")
        if e_lat is None or e_lng is None:
            continue
        e_lat = float(e_lat)
        e_lng = float(e_lng)
        dist = haversine_km(lat, lng, e_lat, e_lng)
        if dist > radius_km + 0.3:
            continue

        seen_names.add(norm_name)
        tourism_type = (tags.get("tourism") or "hotel").lower()
        cat_map = {
            "hotel": "Hotel",
            "guest_house": "Boutique",
            "resort": "Resort",
            "hostel": "Budget",
            "motel": "Budget",
            "apartment": "Boutique",
        }

        stars_val = None
        if tags.get("stars"):
            m = re.search(r"(\d+(?:\.\d+)?)", str(tags["stars"]))
            if m:
                stars_val = min(5.0, float(m.group(1)))

        wifi_flag = _osm_bool(tags.get("internet_access")) or _osm_bool(tags.get("wifi"))
        if str(tags.get("internet_access", "")).lower() in ("wlan", "yes", "wifi") and str(
            tags.get("internet_access:fee", "")
        ).lower() in ("", "no", "free"):
            wifi_flag = True

        parking_flag = _osm_bool(tags.get("parking"))
        pool_flag = _osm_bool(tags.get("swimming_pool"))
        rest_flag = _osm_bool(tags.get("restaurant"))
        breakfast_flag = _osm_bool(tags.get("breakfast"))
        ac_flag = _osm_bool(tags.get("air_conditioning"))

        facilities = []
        if wifi_flag:
            facilities.append("Wi-Fi")
        if breakfast_flag:
            facilities.append("Breakfast")
        if pool_flag:
            facilities.append("Swimming Pool")
        if parking_flag:
            facilities.append("Parking")
        if rest_flag:
            facilities.append("Restaurant")
        if ac_flag:
            facilities.append("AC")

        address = _build_osm_address(tags) or f"Coordinates {e_lat:.4f}, {e_lng:.4f} (OpenStreetMap)"
        phone = tags.get("phone") or tags.get("contact:phone") or ""
        email = tags.get("email") or tags.get("contact:email") or ""
        website = tags.get("website") or tags.get("contact:website") or tags.get("url") or ""
        osm_id = f"{el.get('type', 'node')}-{el.get('id')}"

        results.append(
            {
                "hotel_id": f"EXT-OSM-{osm_id}",
                "source": "openstreetmap",
                "source_label": "External Live Listing (OpenStreetMap)",
                "is_blissful_abodes": False,
                "is_bookable": False,
                "name": name,
                "category": cat_map.get(tourism_type, "Hotel"),
                "address": address,
                "city": tags.get("addr:city") or "",
                "area": tags.get("addr:suburb") or tags.get("addr:neighbourhood") or "",
                "pincode": tags.get("addr:postcode") or "",
                "lat": e_lat,
                "lng": e_lng,
                "distance_km": dist,
                "photos": [],
                "star_rating": stars_val,
                "review_count": 0,
                "reviews": [],
                "available_room_types": [],
                "available_rooms_count": None,
                "rooms": [],
                "check_in_time": tags.get("check_in") or "Contact property",
                "check_out_time": tags.get("check_out") or "Contact property",
                "contact_phone": phone,
                "contact_email": email,
                "website": website,
                "google_maps_uri": f"https://www.google.com/maps/search/?api=1&query={e_lat},{e_lng}",
                "osm_uri": f"https://www.openstreetmap.org/{el.get('type', 'node')}/{el.get('id')}",
                "ac_type": "AC" if ac_flag is True else ("Non-AC" if ac_flag is False else "Unknown"),
                "free_wifi": wifi_flag,
                "free_breakfast": breakfast_flag,
                "swimming_pool": pool_flag,
                "parking": parking_flag,
                "restaurant": rest_flag,
                "family_friendly": None,
                "couple_friendly": None,
                "facilities": facilities,
                "description": tags.get("description") or f"Real {tourism_type.replace('_', ' ')} discovered via OpenStreetMap Overpass.",
                "price_per_night": None,
                "highest_price_per_night": None,
                "price_level_label": "",
                "subtotal": None,
                "gst_rate": None,
                "gst_amount": None,
                "additional_charges": None,
                "additional_charges_detail": "",
                "discount_amount": None,
                "discount_pct": None,
                "discount_label": "",
                "total_price": None,
                "currency": "INR",
                "price_updated_at": now_iso,
                "price_updated_display": format_ist_timestamp(now_iso),
            }
        )
    return results


def fetch_external_hotels(lat, lng, radius_km):
    """
    Fetch external nearby hotels with TTL caching and graceful error reporting.
    Returns (listings, provider_name, status, error_message).
    """
    api_key = get_google_api_key()
    provider = "google_places" if api_key else "openstreetmap"
    cache_key = (provider, round(float(lat), 3), round(float(lng), 3), float(radius_km))

    cached = _SEARCH_CACHE.get(cache_key)
    if cached and (time.time() - cached["ts"]) < get_cache_ttl():
        return (
            [dict(item) for item in cached["items"]],
            cached["provider"],
            "ok" if cached["items"] else "empty",
            None,
        )

    if api_key:
        try:
            items = _fetch_google_places_hotels(lat, lng, radius_km, api_key)
            for item in items:
                _EXTERNAL_BY_ID[item["hotel_id"]] = item
            _SEARCH_CACHE[cache_key] = {"ts": time.time(), "items": items, "provider": "google_places"}
            return items, "google_places", ("ok" if items else "empty"), None
        except Exception as exc:
            # Fall back to OpenStreetMap Overpass if Google Places API fails or quota exceeded
            try:
                osm_items = _fetch_osm_overpass_hotels(lat, lng, radius_km)
                for item in osm_items:
                    _EXTERNAL_BY_ID[item["hotel_id"]] = item
                return (
                    osm_items,
                    "openstreetmap",
                    ("ok" if osm_items else "empty"),
                    f"Google Places API unavailable ({exc}); showing live OpenStreetMap listings instead.",
                )
            except Exception as osm_exc:
                return [], "google_places", "error", f"External hotel providers unavailable: {exc} | {osm_exc}"

    try:
        items = _fetch_osm_overpass_hotels(lat, lng, radius_km)
        for item in items:
            _EXTERNAL_BY_ID[item["hotel_id"]] = item
        _SEARCH_CACHE[cache_key] = {"ts": time.time(), "items": items, "provider": "openstreetmap"}
        return items, "openstreetmap", ("ok" if items else "empty"), None
    except Exception as exc:
        return [], "openstreetmap", "error", f"OpenStreetMap live hotel feed could not be reached: {exc}"


def lookup_external_hotel(hotel_id):
    """Retrieve a cached external hotel listing by ID."""
    item = _EXTERNAL_BY_ID.get(hotel_id)
    return dict(item) if item else None


def enrich_blissful_hotel(
    hotel,
    rooms,
    check_in=None,
    check_out=None,
    guests=1,
    availability_fn=None,
    search_lat=None,
    search_lng=None,
):
    """
    Compute live room availability, INR price breakdown, distance, and value score
    for a Blissful Abodes hotel stored in DynamoDB.
    """
    hotel_rooms = [r for r in rooms if r.get("hotel_id") == hotel.get("hotel_id")]
    nights = 1
    if check_in and check_out:
        try:
            d_in = datetime.fromisoformat(check_in).date()
            d_out = datetime.fromisoformat(check_out).date()
            if d_out > d_in:
                nights = (d_out - d_in).days
        except ValueError:
            nights = 1

    available_rooms = []
    matching_rooms = []
    for rm in hotel_rooms:
        if rm.get("status") == "maintenance":
            continue
        is_avail = rm.get("status") in ("available", "cleaning")
        if check_in and check_out and availability_fn:
            ok, _ = availability_fn(rm["room_id"], check_in, check_out)
            is_avail = ok
        rm_copy = dict(rm)
        rm_copy["is_available_for_stay"] = is_avail
        if is_avail:
            available_rooms.append(rm_copy)
        if int(rm.get("capacity", 1)) >= int(guests or 1) and is_avail:
            matching_rooms.append(rm_copy)

    pricing_pool = matching_rooms or available_rooms or hotel_rooms
    prices = sorted(float(r.get("price_per_night", 0)) for r in pricing_pool if r.get("price_per_night"))
    lowest_rate = prices[0] if prices else 0.0
    highest_rate = prices[-1] if prices else lowest_rate

    breakdown = calculate_booking_breakdown(
        nightly_rate=lowest_rate,
        nights=nights,
        gst_rate=hotel.get("gst_rate"),
        discount_pct=hotel.get("discount_pct", 0),
        discount_label=hotel.get("discount_label", ""),
        additional_charges=hotel.get("additional_charges", 0),
        additional_charges_detail=hotel.get("additional_charges_detail", ""),
    )

    dist = None
    if search_lat is not None and search_lng is not None:
        dist = haversine_km(search_lat, search_lng, hotel["lat"], hotel["lng"])

    reviews = list(hotel.get("reviews") or [])
    if reviews:
        avg_rating = round(
            sum(float(rv.get("rating", 0)) for rv in reviews if rv.get("rating")) / len(reviews),
            1,
        )
    else:
        avg_rating = float(hotel.get("star_rating") or 0)

    room_types = sorted({r.get("room_type", "Standard") for r in (available_rooms or hotel_rooms)})
    has_ac = any(r.get("ac_available", True) for r in hotel_rooms) if hotel_rooms else True
    has_non_ac = any(not r.get("ac_available", True) for r in hotel_rooms) if hotel_rooms else False
    if has_ac and has_non_ac:
        ac_type = "AC / Non-AC"
    elif has_ac:
        ac_type = "AC"
    else:
        ac_type = "Non-AC"

    facility_count = len(hotel.get("facilities") or [])
    # Best value score: balances rating, facilities, discount, proximity, and INR tariff
    value_score = None
    if lowest_rate > 0:
        rating_pts = (avg_rating or 4.0) * 18.0
        facility_pts = min(facility_count, 8) * 2.5
        discount_pts = float(hotel.get("discount_pct") or 0) * 0.8
        dist_penalty = (dist or 0) * 1.2
        price_penalty = lowest_rate / 750.0
        value_score = round(rating_pts + facility_pts + discount_pts - dist_penalty - price_penalty, 2)

    updated_iso = hotel.get("price_updated_at") or hotel.get("created_at")
    return {
        "hotel_id": hotel["hotel_id"],
        "source": "blissful_abodes",
        "source_label": "Blissful Abodes Verified • Direct Booking",
        "is_blissful_abodes": True,
        "is_bookable": len(available_rooms) > 0,
        "name": hotel["name"],
        "category": hotel.get("category", "Boutique"),
        "address": hotel.get("address", ""),
        "city": hotel.get("city", ""),
        "area": hotel.get("area", ""),
        "pincode": hotel.get("pincode", ""),
        "lat": float(hotel["lat"]),
        "lng": float(hotel["lng"]),
        "distance_km": dist,
        "photos": list(hotel.get("photos") or []),
        "star_rating": avg_rating,
        "review_count": len(reviews) or int(hotel.get("review_count") or 0),
        "reviews": reviews,
        "available_room_types": room_types,
        "available_rooms_count": len(available_rooms),
        "matching_rooms_count": len(matching_rooms),
        "rooms": hotel_rooms,
        "primary_room_id": (matching_rooms[0]["room_id"] if matching_rooms else (available_rooms[0]["room_id"] if available_rooms else (hotel_rooms[0]["room_id"] if hotel_rooms else None))),
        "check_in_time": hotel.get("check_in_time", "14:00 IST"),
        "check_out_time": hotel.get("check_out_time", "11:00 IST"),
        "contact_phone": hotel.get("contact_phone", ""),
        "contact_email": hotel.get("contact_email", ""),
        "website": "",
        "google_maps_uri": f"https://www.google.com/maps/search/?api=1&query={hotel['lat']},{hotel['lng']}",
        "ac_type": hotel.get("ac_type") or ac_type,
        "has_ac": has_ac,
        "has_non_ac": has_non_ac,
        "free_wifi": bool(hotel.get("free_wifi")),
        "free_breakfast": bool(hotel.get("free_breakfast")),
        "swimming_pool": bool(hotel.get("swimming_pool")),
        "parking": bool(hotel.get("parking")),
        "restaurant": bool(hotel.get("restaurant")),
        "family_friendly": bool(hotel.get("family_friendly")),
        "couple_friendly": bool(hotel.get("couple_friendly")),
        "facilities": list(hotel.get("facilities") or []),
        "description": hotel.get("description", ""),
        "price_per_night": lowest_rate if lowest_rate > 0 else None,
        "highest_price_per_night": highest_rate if highest_rate > 0 else None,
        "nights": nights,
        "subtotal": breakdown["subtotal"],
        "gst_rate": breakdown["gst_rate"],
        "gst_amount": breakdown["gst_amount"],
        "additional_charges": breakdown["additional_charges"],
        "additional_charges_detail": breakdown["additional_charges_detail"],
        "discount_amount": breakdown["discount_amount"],
        "discount_pct": breakdown["discount_pct"],
        "discount_label": breakdown["discount_label"],
        "total_price": breakdown["final_amount"],
        "currency": "INR",
        "price_level_label": "",
        "value_score": value_score,
        "price_updated_at": updated_iso,
        "price_updated_display": format_ist_timestamp(updated_iso),
    }


def apply_hotel_filters(hotels, filters):
    """Filter combined hotel list according to advanced user criteria."""
    min_budget = filters.get("min_budget")
    max_budget = filters.get("max_budget")
    min_rating = filters.get("min_rating")
    max_distance = filters.get("max_distance")
    category = (filters.get("category") or "").strip().lower()
    ac_filter = (filters.get("ac_type") or "").strip().lower()
    source_filter = (filters.get("source") or "").strip().lower()

    require_wifi = bool(filters.get("free_wifi"))
    require_breakfast = bool(filters.get("free_breakfast"))
    require_pool = bool(filters.get("swimming_pool"))
    require_parking = bool(filters.get("parking"))
    require_restaurant = bool(filters.get("restaurant"))
    require_available = bool(filters.get("available_only"))

    filtered = []
    for h in hotels:
        price = h.get("price_per_night")
        if min_budget is not None and min_budget > 500:
            if price is None or price < min_budget:
                continue
        if max_budget is not None and max_budget < 20000:
            if price is None or price > max_budget:
                continue
        if min_rating:
            rating = h.get("star_rating")
            if rating is None or rating < float(min_rating):
                continue
        if max_distance is not None and h.get("distance_km") is not None:
            if h["distance_km"] > float(max_distance):
                continue
        if category and h.get("category", "").lower() != category:
            continue
        if ac_filter == "ac":
            if h.get("ac_type") not in ("AC", "AC / Non-AC", "AC / Non-AC Options") and not h.get("has_ac"):
                continue
        elif ac_filter == "non-ac":
            if "non-ac" not in str(h.get("ac_type", "")).lower() and not h.get("has_non_ac"):
                continue
        if source_filter == "blissful" and not h.get("is_blissful_abodes"):
            continue
        if source_filter == "external" and h.get("is_blissful_abodes"):
            continue
        if require_wifi and not h.get("free_wifi"):
            continue
        if require_breakfast and not h.get("free_breakfast"):
            continue
        if require_pool and not h.get("swimming_pool"):
            continue
        if require_parking and not h.get("parking"):
            continue
        if require_restaurant and not h.get("restaurant"):
            continue
        if require_available and not h.get("is_bookable"):
            continue
        filtered.append(h)
    return filtered


def sort_hotels(hotels, sort_by="distance_asc"):
    """Sort hotels by INR price, rating, distance, or value for money."""
    items = list(hotels)
    if sort_by == "price_asc":
        return sorted(
            items,
            key=lambda h: (
                h.get("price_per_night") is None,
                h.get("price_per_night") or float("inf"),
                h.get("distance_km") if h.get("distance_km") is not None else float("inf"),
            ),
        )
    if sort_by == "price_desc":
        return sorted(
            items,
            key=lambda h: (
                h.get("price_per_night") is None,
                -(h.get("price_per_night") or 0.0),
                h.get("distance_km") if h.get("distance_km") is not None else float("inf"),
            ),
        )
    if sort_by == "rating_desc":
        return sorted(
            items,
            key=lambda h: (
                h.get("star_rating") is None,
                -(h.get("star_rating") or 0.0),
                -(h.get("review_count") or 0),
                h.get("distance_km") if h.get("distance_km") is not None else float("inf"),
            ),
        )
    if sort_by == "best_value":
        return sorted(
            items,
            key=lambda h: (
                h.get("value_score") is None,
                -(h.get("value_score") or -9999.0),
                h.get("star_rating") is None,
                -(h.get("star_rating") or 0.0),
            ),
        )
    # Default: nearest hotels first
    return sorted(
        items,
        key=lambda h: (
            h.get("distance_km") is None,
            h.get("distance_km") if h.get("distance_km") is not None else float("inf"),
            not h.get("is_bookable", False),
        ),
    )


def build_recommendations(hotels):
    """
    Intelligent recommendation engine highlighting top hotels across 11 categories
    based on real ratings, INR prices, distance, facilities, and verified availability.
    """
    with_price = [h for h in hotels if h.get("price_per_night") is not None]
    with_rating = [h for h in hotels if h.get("star_rating") is not None]

    def _top(pool, key_fn, limit=3):
        return [
            {
                "hotel_id": h["hotel_id"],
                "name": h["name"],
                "area": h.get("area") or h.get("city") or "",
                "distance_km": h.get("distance_km"),
                "price_per_night": h.get("price_per_night"),
                "star_rating": h.get("star_rating"),
                "is_bookable": h.get("is_bookable"),
                "source_label": h.get("source_label"),
            }
            for h in sorted(pool, key=key_fn)[:limit]
        ]

    return {
        "best_budget": {
            "title": "Best Budget Hotels",
            "items": _top(
                [h for h in with_price if h["price_per_night"] <= 3500] or with_price,
                lambda h: (h["price_per_night"], -(h.get("star_rating") or 0), h.get("distance_km") or 999),
            ),
        },
        "best_luxury": {
            "title": "Best Luxury Hotels",
            "items": _top(
                [h for h in with_price if h.get("category") in ("Luxury", "Resort", "Boutique") or h["price_per_night"] >= 4500],
                lambda h: (-(h.get("star_rating") or 0), -h["price_per_night"]),
            ),
        },
        "best_rated": {
            "title": "Best Rated Hotels",
            "items": _top(
                with_rating,
                lambda h: (-(h["star_rating"]), -(h.get("review_count") or 0), h.get("distance_km") or 999),
            ),
        },
        "family_friendly": {
            "title": "Best Family-Friendly Hotels",
            "items": _top(
                [h for h in hotels if h.get("family_friendly")],
                lambda h: (-(h.get("star_rating") or 0), h.get("distance_km") or 999),
            ),
        },
        "couple_friendly": {
            "title": "Best Couple-Friendly Hotels",
            "items": _top(
                [h for h in hotels if h.get("couple_friendly")],
                lambda h: (-(h.get("star_rating") or 0), h.get("distance_km") or 999),
            ),
        },
        "best_facilities": {
            "title": "Hotels with Best Facilities",
            "items": _top(
                [h for h in hotels if len(h.get("facilities") or []) >= 2],
                lambda h: (-len(h.get("facilities") or []), -(h.get("star_rating") or 0)),
            ),
        },
        "free_wifi": {
            "title": "Hotels with Free Wi-Fi",
            "items": _top(
                [h for h in hotels if h.get("free_wifi")],
                lambda h: (-(h.get("star_rating") or 0), h.get("price_per_night") or 999999),
            ),
        },
        "free_breakfast": {
            "title": "Hotels with Free Breakfast",
            "items": _top(
                [h for h in hotels if h.get("free_breakfast")],
                lambda h: (-(h.get("star_rating") or 0), h.get("price_per_night") or 999999),
            ),
        },
        "parking": {
            "title": "Hotels with Parking",
            "items": _top(
                [h for h in hotels if h.get("parking")],
                lambda h: (h.get("distance_km") or 999, -(h.get("star_rating") or 0)),
            ),
        },
        "swimming_pool": {
            "title": "Hotels with Swimming Pools",
            "items": _top(
                [h for h in hotels if h.get("swimming_pool")],
                lambda h: (-(h.get("star_rating") or 0), h.get("price_per_night") or 999999),
            ),
        },
        "restaurant": {
            "title": "Hotels with Restaurants",
            "items": _top(
                [h for h in hotels if h.get("restaurant")],
                lambda h: (-(h.get("star_rating") or 0), h.get("distance_km") or 999),
            ),
        },
    }


def build_price_comparison_summary(hotels):
    """Aggregate lowest, highest, and best-deal INR prices across comparable listings."""
    priced = [h for h in hotels if h.get("price_per_night") is not None and h["price_per_night"] > 0]
    if not priced:
        return {
            "comparable_count": 0,
            "lowest_nightly": None,
            "highest_nightly": None,
            "lowest_total": None,
            "highest_total": None,
            "lowest_hotel": None,
            "highest_hotel": None,
            "best_discount_hotel": None,
        }

    by_nightly = sorted(priced, key=lambda h: h["price_per_night"])
    by_total = sorted(priced, key=lambda h: h.get("total_price") or h["price_per_night"])
    by_discount = sorted(priced, key=lambda h: -(h.get("discount_amount") or 0))
    return {
        "comparable_count": len(priced),
        "lowest_nightly": by_nightly[0]["price_per_night"],
        "highest_nightly": by_nightly[-1]["price_per_night"],
        "lowest_total": by_total[0].get("total_price"),
        "highest_total": by_total[-1].get("total_price"),
        "lowest_hotel": {
            "hotel_id": by_nightly[0]["hotel_id"],
            "name": by_nightly[0]["name"],
            "price_per_night": by_nightly[0]["price_per_night"],
            "total_price": by_nightly[0].get("total_price"),
        },
        "highest_hotel": {
            "hotel_id": by_nightly[-1]["hotel_id"],
            "name": by_nightly[-1]["name"],
            "price_per_night": by_nightly[-1]["price_per_night"],
            "total_price": by_nightly[-1].get("total_price"),
        },
        "best_discount_hotel": (
            {
                "hotel_id": by_discount[0]["hotel_id"],
                "name": by_discount[0]["name"],
                "discount_amount": by_discount[0].get("discount_amount"),
                "discount_label": by_discount[0].get("discount_label"),
            }
            if (by_discount[0].get("discount_amount") or 0) > 0
            else None
        ),
    }


def search_nearby_hotels(
    *,
    location_query="",
    lat=None,
    lng=None,
    radius_km=5,
    check_in=None,
    check_out=None,
    guests=1,
    filters=None,
    sort_by="distance_asc",
    all_hotels=None,
    all_rooms=None,
    availability_fn=None,
):
    """
    End-to-end location-based search pipeline combining Blissful Abodes inventory
    and live external providers (Google Places / OpenStreetMap Overpass).
    """
    all_hotels = all_hotels or []
    all_rooms = all_rooms or []
    filters = filters or {}
    radius_km = float(radius_km or 5)
    if radius_km not in (2.0, 5.0, 10.0, 20.0):
        radius_km = min(max(radius_km, 2.0), 20.0)

    resolved_loc = None
    geo_warning = None

    if lat is not None and lng is not None:
        resolved_loc = reverse_geocode(lat, lng)
    elif location_query:
        resolved_loc, geo_err = geocode_location(location_query, fallback_hotels=all_hotels)
        if not resolved_loc:
            return {
                "ok": False,
                "error": geo_err,
                "location": None,
                "radius_km": radius_km,
                "hotels": [],
                "all_hotels_count": 0,
                "recommendations": build_recommendations([]),
                "comparison_summary": build_price_comparison_summary([]),
                "external_provider": "google_places" if get_google_api_key() else "openstreetmap",
                "external_status": "error",
                "external_message": geo_err,
                "fetched_at_display": format_ist_timestamp(),
            }
        geo_warning = geo_err
    else:
        # Default initial view: Bengaluru city center (MG Road / Indiranagar hub)
        resolved_loc = {
            "lat": 12.9716,
            "lng": 77.5946,
            "formatted_address": "Bengaluru, Karnataka, India",
            "provider": "default",
        }

    s_lat = float(resolved_loc["lat"])
    s_lng = float(resolved_loc["lng"])

    # 1. Blissful Abodes bookable hotels within radius
    ba_within_radius = []
    ba_nearest_outside = []
    for h in all_hotels:
        enriched = enrich_blissful_hotel(
            h,
            all_rooms,
            check_in=check_in,
            check_out=check_out,
            guests=guests,
            availability_fn=availability_fn,
            search_lat=s_lat,
            search_lng=s_lng,
        )
        if enriched["distance_km"] is not None and enriched["distance_km"] <= radius_km:
            ba_within_radius.append(enriched)
        else:
            ba_nearest_outside.append(enriched)

    # 2. Live external hotel discovery
    ext_hotels, ext_provider, ext_status, ext_msg = fetch_external_hotels(
        s_lat, s_lng, radius_km
    )
    if geo_warning and not ext_msg:
        ext_msg = geo_warning

    # Deduplicate external hotels that overlap with Blissful Abodes properties
    ba_names = {h["name"].lower() for h in ba_within_radius}
    dedup_ext = []
    for ext in ext_hotels:
        if ext["name"].lower() in ba_names:
            continue
        too_close_same_name = any(
            haversine_km(ext["lat"], ext["lng"], ba["lat"], ba["lng"]) < 0.05
            and ext["name"].split()[0].lower() == ba["name"].split()[0].lower()
            for ba in ba_within_radius
        )
        if not too_close_same_name:
            dedup_ext.append(ext)

    combined = ba_within_radius + dedup_ext
    filtered = apply_hotel_filters(combined, filters)
    sorted_results = sort_hotels(filtered, sort_by=sort_by)

    return {
        "ok": True,
        "error": None,
        "location": resolved_loc,
        "radius_km": radius_km,
        "hotels": sorted_results,
        "all_hotels_count": len(combined),
        "blissful_count": sum(1 for h in sorted_results if h["is_blissful_abodes"]),
        "external_count": sum(1 for h in sorted_results if not h["is_blissful_abodes"]),
        "nearest_blissful_cities": sorted(
            ba_nearest_outside, key=lambda h: h.get("distance_km") or 9999
        )[:3],
        "recommendations": build_recommendations(combined),
        "comparison_summary": build_price_comparison_summary(sorted_results),
        "external_provider": ext_provider,
        "external_status": ext_status,
        "external_message": ext_msg,
        "fetched_at_display": format_ist_timestamp(),
    }
