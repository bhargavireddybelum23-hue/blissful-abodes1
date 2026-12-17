"""
Automated verification tests for Blissful Abodes Nearby Hotel Finder,
INR Pricing & GST Engine, and Flask Application Endpoints.
"""

from datetime import date, timedelta
import importlib.util
import unittest
from unittest.mock import patch

from hotel_data import get_starter_bookings, get_starter_hotels, get_starter_rooms
import hotel_finder
from pricing import calculate_booking_breakdown, format_inr, format_inr_exact

HAS_FLASK = (
    importlib.util.find_spec("flask") is not None
    and importlib.util.find_spec("boto3") is not None
)


class TestIndianPricing(unittest.TestCase):
    def test_indian_number_formatting(self):
        self.assertEqual(format_inr(999), "₹999")
        self.assertEqual(format_inr(1499), "₹1,499")
        self.assertEqual(format_inr(2500), "₹2,500")
        self.assertEqual(format_inr(125000), "₹1,25,000")
        self.assertEqual(format_inr(12500000), "₹1,25,00,000")
        self.assertEqual(format_inr_exact(4520.5), "₹4,520.50")
        self.assertEqual(format_inr(None), "Price unavailable")

    def test_booking_breakdown_prompt_example(self):
        b = calculate_booking_breakdown(
            nightly_rate=2000,
            nights=2,
            gst_rate=18,
            discount_amount=200,
            additional_charges=0,
        )
        self.assertEqual(b["subtotal"], 4000.0)
        self.assertEqual(b["gst_amount"], 720.0)
        self.assertEqual(b["discount_amount"], 200.0)
        self.assertEqual(b["final_amount"], 4520.0)
        self.assertEqual(b["currency"], "INR")

    def test_booking_breakdown_with_additional_charges_and_slab_gst(self):
        b = calculate_booking_breakdown(
            nightly_rate=999,
            nights=2,
            discount_pct=10,
            additional_charges=150,
        )
        self.assertEqual(b["gst_rate"], 0.0)
        self.assertEqual(b["subtotal"], 1998.0)
        self.assertEqual(b["discount_amount"], 199.8)
        self.assertEqual(b["final_amount"], 1948.2)


class TestHotelFinder(unittest.TestCase):
    def setUp(self):
        self.now = "2026-12-16T13:00:00Z"
        self.hotels = get_starter_hotels(self.now)
        self.rooms = get_starter_rooms(self.now)
        hotel_finder._SEARCH_CACHE.clear()
        hotel_finder._GEOCODE_CACHE.clear()
        hotel_finder._EXTERNAL_BY_ID.clear()

    def test_haversine_distance(self):
        dist = hotel_finder.haversine_km(12.9718, 77.6412, 12.9756, 77.6066)
        self.assertTrue(3.0 < dist < 4.5)

    def test_filters_sorting_and_all_11_recommendations(self):
        enriched = [
            hotel_finder.enrich_blissful_hotel(
                h, self.rooms, search_lat=12.9716, search_lng=77.5946
            )
            for h in self.hotels
        ]

        # Test sorting modes
        by_low = hotel_finder.sort_hotels(enriched, "price_asc")
        self.assertEqual(by_low[0]["price_per_night"], 999.0)  # Jaipur Non-AC budget

        by_high = hotel_finder.sort_hotels(enriched, "price_desc")
        self.assertEqual(by_high[0]["hotel_id"], "HTL-BA-MUM-01")  # ₹5,999 min room

        by_rating = hotel_finder.sort_hotels(enriched, "rating_desc")
        self.assertEqual(by_rating[0]["hotel_id"], "HTL-BA-GOA-01")  # 4.9★

        by_dist = hotel_finder.sort_hotels(enriched, "distance_asc")
        self.assertEqual(by_dist[0]["hotel_id"], "HTL-BA-BLR-02")  # MG Road closest to 12.9716,77.5946

        by_val = hotel_finder.sort_hotels(enriched, "best_value")
        self.assertTrue(len(by_val) == len(enriched))

        # Test filters
        non_ac = hotel_finder.apply_hotel_filters(enriched, {"ac_type": "non-ac"})
        self.assertEqual(len(non_ac), 1)
        self.assertEqual(non_ac[0]["hotel_id"], "HTL-BA-JAI-01")

        pool_only = hotel_finder.apply_hotel_filters(enriched, {"swimming_pool": True})
        self.assertTrue(all(h["swimming_pool"] for h in pool_only))
        self.assertEqual(len(pool_only), 4)

        budget_under_2000 = hotel_finder.apply_hotel_filters(
            enriched, {"min_budget": 500, "max_budget": 2000}
        )
        self.assertEqual({h["hotel_id"] for h in budget_under_2000}, {"HTL-BA-BLR-02", "HTL-BA-JAI-01"})

        # Test all 11 recommendation buckets exist
        recs = hotel_finder.build_recommendations(enriched)
        expected_keys = {
            "best_budget",
            "best_luxury",
            "best_rated",
            "family_friendly",
            "couple_friendly",
            "best_facilities",
            "free_wifi",
            "free_breakfast",
            "parking",
            "swimming_pool",
            "restaurant",
        }
        self.assertEqual(set(recs.keys()), expected_keys)
        for key in expected_keys:
            self.assertTrue(len(recs[key]["items"]) > 0, f"Empty recommendation bucket: {key}")

    def test_search_nearby_with_mocked_osm(self):
        def fake_geocode(query, fallback_hotels=None):
            return {
                "lat": 12.9716,
                "lng": 77.5946,
                "formatted_address": "Bengaluru, Karnataka, India",
                "provider": "nominatim",
            }, None

        def fake_fetch_ext(lat, lng, radius_km):
            ext = [
                {
                    "hotel_id": "EXT-OSM-node-12345",
                    "source": "openstreetmap",
                    "source_label": "External Live Listing (OpenStreetMap)",
                    "is_blissful_abodes": False,
                    "is_bookable": False,
                    "name": "Real Heritage Residency",
                    "category": "Hotel",
                    "address": "St Marks Road, Bengaluru 560001",
                    "lat": 12.9722,
                    "lng": 77.6010,
                    "distance_km": 0.7,
                    "photos": [],
                    "star_rating": 4.0,
                    "review_count": 0,
                    "reviews": [],
                    "available_room_types": [],
                    "available_rooms_count": None,
                    "check_in_time": "Contact property",
                    "check_out_time": "Contact property",
                    "contact_phone": "+91 80 2222 1111",
                    "contact_email": "",
                    "website": "https://example.org",
                    "google_maps_uri": "https://www.google.com/maps/search/?api=1&query=12.9722,77.6010",
                    "ac_type": "AC",
                    "free_wifi": True,
                    "free_breakfast": None,
                    "swimming_pool": False,
                    "parking": True,
                    "restaurant": True,
                    "family_friendly": None,
                    "couple_friendly": None,
                    "facilities": ["Wi-Fi", "Parking", "Restaurant", "AC"],
                    "description": "OpenStreetMap listing",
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
                    "price_updated_at": self.now,
                    "price_updated_display": "16 Dec 2026, 06:30 PM IST",
                }
            ]
            return ext, "openstreetmap", "ok", None

        with patch.object(hotel_finder, "geocode_location", side_effect=fake_geocode), patch.object(
            hotel_finder, "fetch_external_hotels", side_effect=fake_fetch_ext
        ):
            res = hotel_finder.search_nearby_hotels(
                location_query="Bengaluru",
                radius_km=10,
                check_in=(date.today() + timedelta(days=1)).isoformat(),
                check_out=(date.today() + timedelta(days=3)).isoformat(),
                guests=2,
                sort_by="price_asc",
                all_hotels=self.hotels,
                all_rooms=self.rooms,
            )

        self.assertTrue(res["ok"])
        self.assertEqual(res["blissful_count"], 2)
        self.assertEqual(res["external_count"], 1)
        self.assertEqual(res["hotels"][0]["hotel_id"], "HTL-BA-BLR-02")
        self.assertEqual(res["hotels"][0]["price_per_night"], 1499.0)
        ext_item = [h for h in res["hotels"] if not h["is_blissful_abodes"]][0]
        self.assertIsNone(ext_item["price_per_night"])
        self.assertEqual(res["comparison_summary"]["lowest_nightly"], 1499.0)

    def test_geocode_error_handled_cleanly(self):
        with patch.object(
            hotel_finder,
            "geocode_location",
            return_value=(None, "No location matched 'XyzUnknownPlace999'."),
        ):
            res = hotel_finder.search_nearby_hotels(
                location_query="XyzUnknownPlace999",
                radius_km=5,
                all_hotels=self.hotels,
                all_rooms=self.rooms,
            )
        self.assertFalse(res["ok"])
        self.assertIn("No location matched", res["error"])
        self.assertEqual(res["hotels"], [])

    def test_starter_bookings_inr(self):
        bookings = get_starter_bookings(self.now)
        self.assertTrue(all(b["currency"] == "INR" for b in bookings))
        self.assertTrue(all(b["gst_amount"] > 0 for b in bookings))


@unittest.skipUnless(HAS_FLASK, "Flask/Boto3 not installed in current Python environment")
class TestFlaskRoutes(unittest.TestCase):
    def setUp(self):
        import app as flask_app_module

        flask_app_module.app.config["TESTING"] = True
        self.client = flask_app_module.app.test_client()

    def test_public_pages_render_inr(self):
        for route in ["/", "/nearby", "/compare", "/rooms", "/hotel/HTL-BA-BLR-01", "/health"]:
            resp = self.client.get(route)
            self.assertEqual(resp.status_code, 200, f"Failed route {route}")
            if route != "/health":
                self.assertIn("₹", resp.get_data(as_text=True))


if __name__ == "__main__":
    unittest.main()
