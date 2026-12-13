"""Tool: what each kind of place typically costs and how long people spend there.

OpenStreetMap has no prices, so these are typical per-person figures for each category, set by currency.
The model never writes a price: every number in a plan comes from here or from a curated entry.
"""

# category: (INR per person, USD per person, typical minutes, indoor)
CATEGORY = {
    "cafe": (350, 9, 60, True),
    "restaurant": (650, 25, 75, True),
    "veg_restaurant": (450, 20, 70, True),
    "fast_food": (250, 12, 40, True),
    "ice_cream": (180, 6, 25, True),
    "bakery": (200, 8, 30, True),
    "food_court": (300, 15, 45, True),
    "pub": (1200, 35, 90, True),
    "park": (0, 0, 60, False),
    "garden": (30, 0, 60, False),
    "lake": (0, 0, 50, False),
    "viewpoint": (0, 0, 40, False),
    "museum": (150, 20, 75, True),
    "playground": (0, 0, 60, False),
    "zoo": (200, 25, 120, False),
    "water_park": (900, 40, 180, False),
    "gallery": (0, 0, 50, True),
    "arts_centre": (300, 15, 90, True),
    "music_venue": (700, 30, 120, True),
    "live_music_bar": (1000, 30, 120, True),
    "theatre": (450, 45, 120, True),
    "cinema": (350, 16, 150, True),
    "bookshop": (0, 0, 40, True),
    "library": (0, 0, 60, True),
    "board_games": (400, 15, 90, True),
    "arcade": (500, 20, 60, True),
    "comedy": (600, 25, 90, True),
    "market": (300, 20, 60, False),
    "mall": (500, 30, 90, True),
    "heritage": (50, 15, 60, False),
    "worship": (0, 0, 40, True),
    "ghat": (0, 0, 45, False),
    "beach": (0, 0, 75, False),
    "peak": (0, 0, 90, False),
    "spa": (1500, 60, 90, True),
    "adventure": (1800, 25, 150, False),
    "event": (500, 25, 120, True),
}


def typical(category: str, currency: str) -> tuple[float, int, bool]:
    inr, usd, minutes, indoor = CATEGORY.get(category, (300, 15, 60, True))
    if currency == "INR":
        return float(inr), minutes, indoor
    rate = {"USD": 1.0, "EUR": 0.92, "GBP": 0.8}.get(currency, 1.0)
    return round(usd * rate, 2), minutes, indoor
