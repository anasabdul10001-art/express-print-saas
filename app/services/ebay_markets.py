"""The eBay sites a new listing can be put on.

site_id: Trading API site (X-EBAY-API-SITEID), site: its <Site> name,
marketplace: the id the REST APIs (business policies) use, tree: the category
tree of that site, country: the site's own country (the usual item location),
language: the listing language the page proposes for it, no_id: the site's value for
"this product has no EAN".
"""

MARKETS = {
    "DE": {"name": "eBay.de (Deutschland)", "site_id": "77", "site": "Germany", "marketplace": "EBAY_DE",
           "currency": "EUR", "tree": "77", "country": "DE", "language": "de",
           "no_id": "Nicht zutreffend"},
    "AT": {"name": "eBay.at (Österreich)", "site_id": "16", "site": "Austria", "marketplace": "EBAY_AT",
           "currency": "EUR", "tree": "16", "country": "AT", "language": "de",
           "no_id": "Nicht zutreffend"},
    "CH": {"name": "eBay.ch (Schweiz)", "site_id": "193", "site": "Switzerland", "marketplace": "EBAY_CH",
           "currency": "CHF", "tree": "193", "country": "CH", "language": "de",
           "no_id": "Nicht zutreffend"},
    "US": {"name": "eBay.com (USA)", "site_id": "0", "site": "US", "marketplace": "EBAY_US",
           "currency": "USD", "tree": "0", "country": "US", "language": "en",
           "no_id": "Does not apply"},
    "GB": {"name": "eBay.co.uk (Großbritannien)", "site_id": "3", "site": "UK", "marketplace": "EBAY_GB",
           "currency": "GBP", "tree": "3", "country": "GB", "language": "en",
           "no_id": "Does not apply"},
    "IE": {"name": "eBay.ie (Irland)", "site_id": "205", "site": "Ireland", "marketplace": "EBAY_IE",
           "currency": "EUR", "tree": "205", "country": "IE", "language": "en",
           "no_id": "Does not apply"},
    "CA": {"name": "eBay.ca (Kanada)", "site_id": "2", "site": "Canada", "marketplace": "EBAY_CA",
           "currency": "CAD", "tree": "2", "country": "CA", "language": "en",
           "no_id": "Does not apply"},
    "AU": {"name": "eBay.com.au (Australien)", "site_id": "15", "site": "Australia", "marketplace": "EBAY_AU",
           "currency": "AUD", "tree": "15", "country": "AU", "language": "en",
           "no_id": "Does not apply"},
    "FR": {"name": "eBay.fr (Frankreich)", "site_id": "71", "site": "France", "marketplace": "EBAY_FR",
           "currency": "EUR", "tree": "71", "country": "FR", "language": "fr",
           "no_id": "Non applicable"},
    "IT": {"name": "eBay.it (Italien)", "site_id": "101", "site": "Italy", "marketplace": "EBAY_IT",
           "currency": "EUR", "tree": "101", "country": "IT", "language": "it",
           "no_id": "Non applicabile"},
    "ES": {"name": "eBay.es (Spanien)", "site_id": "186", "site": "Spain", "marketplace": "EBAY_ES",
           "currency": "EUR", "tree": "186", "country": "ES", "language": "es",
           "no_id": "No aplicable"},
    "NL": {"name": "eBay.nl (Niederlande)", "site_id": "146", "site": "Netherlands", "marketplace": "EBAY_NL",
           "currency": "EUR", "tree": "146", "country": "NL", "language": "nl",
           "no_id": "Niet van toepassing"},
    "BE_NL": {"name": "eBay.be (Belgien, Niederländisch)", "site_id": "123", "site": "Belgium_Dutch",
              "marketplace": "EBAY_BE", "currency": "EUR", "tree": "123", "country": "BE", "language": "nl",
              "no_id": "Niet van toepassing"},
    "BE_FR": {"name": "eBay.be (Belgien, Französisch)", "site_id": "23", "site": "Belgium_French",
              "marketplace": "EBAY_BE", "currency": "EUR", "tree": "23", "country": "BE", "language": "fr",
              "no_id": "Non applicable"},
    "PL": {"name": "eBay.pl (Polen)", "site_id": "212", "site": "Poland", "marketplace": "EBAY_PL",
           "currency": "PLN", "tree": "212", "country": "PL", "language": "pl",
           "no_id": "Nie dotyczy"},
}


def get(code: str) -> dict:
    """The market for a code; the router only lets known codes through."""
    return MARKETS[code]


def public_list() -> list[dict]:
    return [{"code": code, "name": m["name"], "currency": m["currency"], "country": m["country"],
             "language": m["language"]} for code, m in MARKETS.items()]
