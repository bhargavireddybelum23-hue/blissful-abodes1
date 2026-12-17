"""
Indian Currency (INR) Formatting & Hotel GST Pricing Engine
-----------------------------------------------------------
Provides consistent Indian Rupee (₹) formatting using the Indian numbering
system (e.g., ₹1,25,000) and transparent booking price breakdowns including
nightly tariff, subtotal, applicable GST, additional charges, and discounts.
"""

from decimal import Decimal, ROUND_HALF_UP


def _to_float(value):
    if value is None or value == "":
        return None
    if isinstance(value, Decimal):
        return float(value)
    return float(value)


def format_indian_digits(integer_str):
    """Group digits using the Indian numbering system: 1,25,000."""
    if len(integer_str) <= 3:
        return integer_str
    last_three = integer_str[-3:]
    rest = integer_str[:-3]
    groups = []
    while len(rest) > 2:
        groups.append(rest[-2:])
        rest = rest[:-2]
    if rest:
        groups.append(rest)
    groups.reverse()
    return ",".join(groups) + "," + last_three


def format_inr(amount, decimals=0):
    """
    Format a numeric amount as Indian Rupees with Indian digit grouping.
    Examples:
      format_inr(999) -> '₹999'
      format_inr(2500) -> '₹2,500'
      format_inr(125000) -> '₹1,25,000'
      format_inr(4520.5, 2) -> '₹4,520.50'
    """
    val = _to_float(amount)
    if val is None:
        return "Price unavailable"

    negative = val < 0
    val = abs(val)
    quant = Decimal("1") if decimals <= 0 else Decimal("1." + "0" * decimals)
    rounded = Decimal(str(val)).quantize(quant, rounding=ROUND_HALF_UP)

    if decimals <= 0:
        int_part = str(int(rounded))
        formatted = format_indian_digits(int_part)
    else:
        raw = f"{rounded:.{decimals}f}"
        int_part, frac_part = raw.split(".")
        formatted = f"{format_indian_digits(int_part)}.{frac_part}"

    return f"-₹{formatted}" if negative else f"₹{formatted}"


def format_inr_exact(amount):
    """Format INR with 2 decimal places when fractional paise exist, else whole rupees."""
    val = _to_float(amount)
    if val is None:
        return "Price unavailable"
    if abs(val - round(val)) < 0.005:
        return format_inr(round(val), decimals=0)
    return format_inr(val, decimals=2)


def get_indian_hotel_gst_rate(nightly_rate, explicit_rate=None):
    """
    Determine applicable Indian GST slab for hotel accommodation:
      - Up to ₹1,000 / night: 0%
      - ₹1,001 to ₹7,500 / night: 12%
      - Above ₹7,500 / night: 18%
    If explicit_rate is provided on the property/room, validate and use it.
    """
    if explicit_rate is not None:
        try:
            rate = float(explicit_rate)
            if 0 <= rate <= 28:
                return round(rate, 2)
        except (TypeError, ValueError):
            pass

    rate_val = _to_float(nightly_rate) or 0.0
    if rate_val <= 1000:
        return 0.0
    if rate_val <= 7500:
        return 12.0
    return 18.0


def calculate_booking_breakdown(
    nightly_rate,
    nights=1,
    gst_rate=None,
    discount_amount=0.0,
    discount_pct=0.0,
    discount_label="",
    additional_charges=0.0,
    additional_charges_detail="",
):
    """
    Compute complete INR booking breakdown:
      subtotal = nightly_rate * nights
      gst_amount = subtotal * (effective_gst_rate / 100)
      discount = fixed discount_amount or subtotal * (discount_pct / 100)
      final_amount = max(0, subtotal + gst_amount + additional_charges - discount)
    """
    rate = round(float(nightly_rate or 0), 2)
    nights_count = max(1, int(nights or 1))
    subtotal = round(rate * nights_count, 2)

    effective_gst_rate = get_indian_hotel_gst_rate(rate, gst_rate)
    gst_amount = round(subtotal * (effective_gst_rate / 100.0), 2)

    fixed_disc = round(float(discount_amount or 0), 2)
    pct_disc = round(float(discount_pct or 0), 2)
    if fixed_disc <= 0 and pct_disc > 0:
        fixed_disc = round(subtotal * (pct_disc / 100.0), 2)

    # Cap discount so payable amount cannot go below zero before taxes
    applied_discount = round(min(fixed_disc, subtotal + additional_charges), 2)
    add_charges = round(max(0.0, float(additional_charges or 0)), 2)

    final_amount = round(
        max(0.0, subtotal + gst_amount + add_charges - applied_discount), 2
    )

    return {
        "currency": "INR",
        "currency_symbol": "₹",
        "nightly_rate": rate,
        "nights": nights_count,
        "subtotal": subtotal,
        "gst_rate": effective_gst_rate,
        "gst_amount": gst_amount,
        "additional_charges": add_charges,
        "additional_charges_detail": additional_charges_detail
        or ("Facility & housekeeping service fee" if add_charges > 0 else "None"),
        "discount_amount": applied_discount,
        "discount_pct": pct_disc,
        "discount_label": discount_label
        or (f"{pct_disc:.0f}% Special Offer" if pct_disc > 0 else "Special Offer"),
        "final_amount": final_amount,
    }
