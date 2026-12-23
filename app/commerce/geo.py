"""Distance and delivery-ETA model.

ETA = prep time of the slowest item + travel time.
travel = straight-line (haversine) km x 1.3 road factor, at 25 km/h city speed, + 5 min pickup/handoff.
"""

import math

ROAD_FACTOR = 1.3
CITY_SPEED_KMPH = 25.0
HANDOFF_MINUTES = 5

# Default delivery points (city centres) used for eval users who don't give an address.
CITY_CENTRES: dict[str, tuple[float, float]] = {
    "Bengaluru": (12.9716, 77.5946),
    "Mumbai": (19.0760, 72.8777),
    "Delhi": (28.6139, 77.2090),
    "Hyderabad": (17.3850, 78.4867),
    "Chennai": (13.0827, 80.2707),
    "Pune": (18.5204, 73.8567),
}

# Neighbourhoods offered at sign-up (we have no geocoder, so the user picks one).
LOCALITIES: dict[str, dict[str, tuple[float, float]]] = {
    "Bengaluru": {"MG Road": (12.9756, 77.6050), "Indiranagar": (12.9719, 77.6412), "Koramangala": (12.9352, 77.6245), "Malleshwaram": (13.0035, 77.5710), "Jayanagar": (12.9250, 77.5938)},
    "Mumbai": {"Bandra West": (19.0596, 72.8295), "Andheri East": (19.1136, 72.8697), "Powai": (19.1176, 72.9060), "Dadar": (19.0178, 72.8478)},
    "Delhi": {"Connaught Place": (28.6315, 77.2167), "Hauz Khas": (28.5494, 77.2001), "Karol Bagh": (28.6519, 77.1909), "Lajpat Nagar": (28.5677, 77.2433)},
    "Hyderabad": {"Banjara Hills": (17.4126, 78.4482), "Ameerpet": (17.4375, 78.4482), "Secunderabad": (17.4399, 78.4983), "Charminar": (17.3616, 78.4747)},
    "Chennai": {"T. Nagar": (13.0418, 80.2341), "Mylapore": (13.0368, 80.2676), "Egmore": (13.0732, 80.2609), "Anna Nagar": (13.0850, 80.2101)},
    "Pune": {"Shivajinagar": (18.5308, 73.8475), "Koregaon Park": (18.5362, 73.8940), "Kothrud": (18.5074, 73.8077), "Viman Nagar": (18.5679, 73.9143)},
}

CITIES = tuple(CITY_CENTRES)


def normalise_city(city: str | None) -> str | None:
    if not city:
        return None
    aliases = {"bangalore": "Bengaluru", "bombay": "Mumbai", "new delhi": "Delhi", "madras": "Chennai", "poona": "Pune"}
    key = city.strip().lower()
    if key in aliases:
        return aliases[key]
    for c in CITIES:
        if c.lower() == key:
            return c
    return None


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = math.radians(lat2 - lat1), math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def travel_minutes(distance_km: float) -> int:
    return math.ceil(distance_km * ROAD_FACTOR / CITY_SPEED_KMPH * 60) + HANDOFF_MINUTES


def eta_minutes(prep_minutes: int, distance_km: float) -> int:
    return prep_minutes + travel_minutes(distance_km)
