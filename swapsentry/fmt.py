"""How each kind of fact value is written in a memo."""

import math
from typing import Any


def fmt(value: Any, unit: str) -> str:
    if unit == "flag":
        return str(value).lower()
    if unit == "text" or not isinstance(value, (int, float)):
        return str(value)
    if unit == "usd":
        return f"${value:,.0f}" if abs(value) >= 1000 else f"${value:,.2f}"
    if unit == "price":
        if abs(value) >= 1 or value == 0:
            return f"${value:,.2f}" if abs(value) >= 10 else f"${value:,.4f}"
        digits = max(4, 3 - math.floor(math.log10(abs(value))))  # four significant digits for small prices
        return f"${value:.{digits}f}"
    if unit == "pct":
        return f"{value:+.2f}%" if value < 0 else f"{value:.2f}%"
    if unit == "count":
        return f"{value:,.0f}"
    if unit == "days":
        if value * 24 < 1:
            minutes = max(round(value * 1440), 1)
            return f"{minutes} minute" + ("" if minutes == 1 else "s")
        if value < 1:
            return f"{value * 24:.1f} hours"
        if float(value).is_integer():
            return f"{value:.0f} day" + ("" if value == 1 else "s")
        return f"{value:.1f} days"
    return f"{value:.2f}"
