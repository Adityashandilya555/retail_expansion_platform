"""What an address looks like in each country a client works in (`org.locale.country`): the
region list and its name, and the postal code's pattern, name and error. The compiler writes them
into an address field's schema, so the form and the API read them from there and never assume a
country. A country without an entry gets a plain address: free-text region and postal code."""

from dataclasses import dataclass


@dataclass(frozen=True)
class AddressRules:
    region_label: str
    """What its `state` part is called, e.g. "State", "Emirate"."""
    regions: tuple[str, ...] = ()
    """The region list a form offers; empty: free text."""
    postal_label: str = "Postal code"
    postal_pattern: str | None = None
    """A regex the postal code must match; None: any text."""
    postal_message: str | None = None
    """What a postal code that doesn't match is told."""
    postal_numeric: bool = False
    """Digits only (a numeric keypad, no letters typed)."""


INDIA = AddressRules(
    region_label="State",
    regions=(
        *("Andhra Pradesh", "Arunachal Pradesh", "Assam", "Bihar", "Chhattisgarh", "Goa"),
        *("Gujarat", "Haryana", "Himachal Pradesh", "Jharkhand", "Karnataka", "Kerala"),
        *("Madhya Pradesh", "Maharashtra", "Manipur", "Meghalaya", "Mizoram", "Nagaland"),
        *("Odisha", "Punjab", "Rajasthan", "Sikkim", "Tamil Nadu", "Telangana", "Tripura"),
        *("Uttar Pradesh", "Uttarakhand", "West Bengal"),
        # the union territories
        *("Andaman and Nicobar Islands", "Chandigarh"),
        *("Dadra and Nagar Haveli and Daman and Diu", "Delhi", "Jammu and Kashmir", "Ladakh"),
        *("Lakshadweep", "Puducherry"),
    ),
    postal_label="PIN code",
    postal_pattern="^[1-9][0-9]{5}$",
    postal_message="Enter a 6-digit PIN code",
    postal_numeric=True,
)
"""India's 28 states and 8 union territories, and its PIN code (S3-55)."""

COUNTRIES: dict[str, AddressRules] = {
    "IN": INDIA,
    "AE": AddressRules(
        region_label="Emirate",
        regions=("Abu Dhabi", "Ajman", "Dubai", "Fujairah", "Ras Al Khaimah", "Sharjah"),
        postal_label="P.O. Box",
    ),
    "GB": AddressRules(
        region_label="County",
        postal_label="Postcode",
        postal_pattern=r"^[A-Za-z]{1,2}[0-9][0-9A-Za-z]? ?[0-9][A-Za-z]{2}$",
        postal_message="Enter a UK postcode, e.g. SW1A 1AA",
    ),
    "US": AddressRules(
        region_label="State",
        postal_label="ZIP code",
        postal_pattern=r"^[0-9]{5}(-[0-9]{4})?$",
        postal_message="Enter a 5-digit ZIP code",
    ),
}

ANYWHERE = AddressRules(region_label="Region")


def address_rules(country: str) -> AddressRules:
    return COUNTRIES.get(country, ANYWHERE)
