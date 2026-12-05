import pytest
from django.db import IntegrityError
from django.urls import reverse

from apps.reference.models import Corridor, Country, Currency, Provider

pytestmark = pytest.mark.django_db


def test_seeds_twenty_four_corridors():
    assert Corridor.objects.count() == 24  # US, UK, EU and Canada x 6 receiving countries
    assert set(Country.objects.filter(is_sending=True).values_list("code", flat=True)) == {
        "US", "GB", "CA", *EURO_SENDERS,
    }  # fmt: skip
    assert Country.objects.filter(is_receiving=True).count() == 6


def test_canada_sends_cad_with_providers_that_serve_the_us_uk_and_eu():
    canada = Country.objects.get(code="CA")
    assert canada.currency_id == "CAD" and canada.corridor_country_id == "CA"
    assert canada.outbound_corridors.count() == 6
    wise = Provider.objects.get(slug="wise")
    assert set(
        wise.corridors.filter(send_country="CA").values_list("receive_country", flat=True)
    ) == {"NG", "GH", "KE", "ZA", "EG"}  # Wise's US destinations
    assert not Provider.objects.get(slug="chipper-cash").corridors.filter(send_country="CA")
    assert not Provider.objects.get(slug="revolut").corridors.filter(send_country="CA")


EURO_SENDERS = {"AT", "BE", "FI", "FR", "DE", "IE", "IT", "NL", "PT", "ES"}


def test_euro_area_senders_are_priced_with_eu_corridors():
    euro = Country.objects.filter(code__in=EURO_SENDERS)
    assert euro.count() == 10
    assert {(c.currency_id, c.corridor_country_id) for c in euro} == {("EUR", "EU")}
    # The EU market keeps its corridors but is no longer offered as a sender itself.
    eu = Country.objects.get(code="EU")
    assert not eu.is_sending and eu.outbound_corridors.count() == 6
    assert Country.objects.get(code="GB").corridor_country_id == "GB"


def test_corridor_currencies_match_country_currencies():
    for corridor in Corridor.objects.select_related("send_country", "receive_country"):
        assert corridor.send_currency_id == corridor.send_country.currency_id
        assert corridor.receive_currency_id == corridor.receive_country.currency_id


def test_corridor_code():
    corridor = Corridor.objects.get(send_country="GB", receive_country="NG")
    assert corridor.code == "GB-GBP-NG-NGN"


@pytest.mark.parametrize(
    ("slug", "expected_count"),
    [
        ("wise", 20),  # 4 senders (US, UK, EU, Canada) x 5 receivers (no TZ)
        ("remitly", 24),
        ("chipper-cash", 8),  # US, UK x NG, GH, KE, ZA
        ("revolut", 10),  # UK, EU x 5
        ("opay", 8),  # 4 senders x NG, EG
    ],
)
def test_provider_corridor_coverage(slug, expected_count):
    assert Provider.objects.get(slug=slug).corridors.count() == expected_count


def test_wise_refreshes_every_five_minutes():
    assert Provider.objects.get(slug="wise").update_interval.total_seconds() == 300


def test_corridor_is_unique():
    with pytest.raises(IntegrityError):
        Corridor.objects.create(
            send_country_id="GB",
            send_currency_id="GBP",
            receive_country_id="NG",
            receive_currency_id="NGN",
        )


def test_corridor_rejects_same_country():
    with pytest.raises(IntegrityError):
        Corridor.objects.create(
            send_country_id="NG",
            send_currency_id="NGN",
            receive_country_id="NG",
            receive_currency_id="NGN",
        )


def test_currency_list_endpoint(client):
    response = client.get(reverse("currency-list"))
    assert response.status_code == 200
    # 9 launch currencies + 35 other African currencies (migration 0005)
    assert len(response.json()) == Currency.objects.count() == 45


@pytest.mark.parametrize(("role", "expected"), [("sending", 13), ("receiving", 6), (None, 20)])
def test_country_list_role_filter(client, role, expected):
    params = {"role": role} if role else {}
    response = client.get(reverse("country-list"), params)
    assert response.status_code == 200
    assert len(response.json()) == expected


def test_corridor_list_endpoint(client):
    response = client.get(reverse("corridor-list"))
    assert response.status_code == 200
    assert "GB-GBP-NG-NGN" in {c["code"] for c in response.json()}


def test_provider_detail_endpoint(client):
    response = client.get(reverse("provider-detail", args=["wise"]))
    assert response.status_code == 200
    body = response.json()
    assert body["integration_method"] == "public_api"
    assert "US-USD-TZ-TZS" not in body["corridors"]
    assert "US-USD-NG-NGN" in body["corridors"]
