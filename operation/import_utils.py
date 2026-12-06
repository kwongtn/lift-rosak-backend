"""Shared by the two importers a person runs: `import_station_locations` (GTFS) and
`import_osm_assets` (OpenStreetMap). Both read data from outside, so every read is
bounded and every message printed back is cleaned. The equipment download uses
`without_suffix`."""

import math
import re
import unicodedata

import requests
from django.core.management.base import CommandError

USER_AGENT = "equipment-import/1.0"  # generic: no project or personal details

# A flat projection around 4 degrees north, for distances of a few hundred metres.
# shortcut: under 1% off anywhere in Malaysia; use geography distances if the
# importers ever cover other latitudes.
_M_PER_DEG_LAT = 110_574.0
_M_PER_DEG_LON = 111_320.0 * math.cos(math.radians(4.0))

# "KA01/KS01(PKL)": the suffix only keeps a code unique in our table.
_SUFFIX = re.compile(r"\([^()]*\)")
_LEADING_ZEROS = re.compile(r"(?<![0-9])0+(?=[0-9])")


def without_suffix(code: str | None) -> str:
    """A station code as the public knows it ("KA04(PKL)" gives "KA04")."""
    return _SUFFIX.sub("", code or "").strip()


def split_codes(value: str | None) -> set[str]:
    """Every station code in a code field or an OpenStreetMap `ref`, comparable:
    upper case, no spaces, no leading zeros ("kj 01; KS02(PKL)" gives KJ1, KS2)."""
    parts = re.split(r"[;/]", without_suffix(value))
    codes = (_LEADING_ZEROS.sub("", "".join(part.split()).upper()) for part in parts)
    return {code for code in codes if code}


def normalise_name(value: str | None) -> str:
    """A station name, comparable: case, punctuation and spacing ignored."""
    folded = unicodedata.normalize("NFKC", value or "").casefold()
    return " ".join(re.sub(r"[\W_]+", " ", folded).split())


def project(lon: float, lat: float) -> tuple[float, float]:
    """Longitude and latitude as metres on the flat projection."""
    return lon * _M_PER_DEG_LON, lat * _M_PER_DEG_LAT


def printable(text: object, limit: int = 80) -> str:
    """Outside text made safe to print: no control characters, not too long."""
    return "".join(c for c in str(text) if c.isprintable())[:limit]


def _too_large(name: str, max_bytes: int) -> CommandError:
    return CommandError(f"{name} is larger than {max_bytes} bytes: refused.")


def read_file(path: str, max_bytes: int) -> bytes:
    try:
        with open(path, "rb") as handle:
            data = handle.read(max_bytes + 1)
    except OSError as exc:
        raise CommandError(f"Cannot read {path}: {exc.strerror or exc}") from None
    if len(data) > max_bytes:
        raise _too_large(path, max_bytes)
    return data


def download(
    url: str,
    max_bytes: int,
    *,
    form: dict[str, str] | None = None,
    timeout: tuple[int, int] = (10, 60),
) -> bytes:
    """GET `url`, or POST `form` to it, reading at most `max_bytes`."""
    data = bytearray()
    try:
        with requests.request(
            "GET" if form is None else "POST",
            url,
            data=form,
            headers={"User-Agent": USER_AGENT},
            timeout=timeout,
            stream=True,
        ) as response:
            response.raise_for_status()
            for chunk in response.iter_content(65536):
                data += chunk
                if len(data) > max_bytes:
                    raise _too_large(url, max_bytes)
    except requests.RequestException as exc:
        raise CommandError(f"Could not download {url}: {printable(exc, 200)}") from None
    return bytes(data)
