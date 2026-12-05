"""Add Canada (CAD) as a sending country with corridors to the six receiving countries.

CAD mid-market rates are USD cross rates (strategy doc §3.1): CAD/NGN = 1/(USD/CAD) x
(USD/NGN). Open Exchange Rates fetches USD/CAD automatically once the currency row exists.

Canada is served by every provider that already serves all of US, UK and EU (adjust a
provider's corridors in Django admin if it does not send from Canada).
"""

from django.db import migrations

ESTABLISHED_SENDERS = {"US", "GB", "EU"}


def add(apps, schema_editor):
    Currency = apps.get_model("reference", "Currency")
    Country = apps.get_model("reference", "Country")
    Corridor = apps.get_model("reference", "Corridor")
    Provider = apps.get_model("reference", "Provider")

    Currency.objects.update_or_create(
        code="CAD", defaults={"name": "Canadian Dollar", "symbol": "C$", "minor_units": 2}
    )
    canada, _ = Country.objects.update_or_create(
        code="CA",
        defaults={
            "name": "Canada",
            "kind": "country",
            "currency_id": "CAD",
            "is_sending": True,
            "is_active": True,
        },
    )
    receiving = list(Country.objects.filter(code__in=["NG", "GH", "KE", "TZ", "EG", "ZA"]))
    corridors = {
        recv.code: Corridor.objects.get_or_create(
            send_country=canada,
            send_currency_id="CAD",
            receive_country=recv,
            receive_currency_id=recv.currency_id,
        )[0]
        for recv in receiving
    }
    for provider in Provider.objects.all():
        routes = provider.corridors.all()
        senders = set(routes.values_list("send_country_id", flat=True))
        if not ESTABLISHED_SENDERS <= senders:
            continue
        # Same destinations as the provider offers from the US.
        destinations = routes.filter(send_country_id="US").values_list(
            "receive_country_id", flat=True
        )
        provider.corridors.add(*[corridors[code] for code in destinations if code in corridors])


def remove(apps, schema_editor):
    Corridor = apps.get_model("reference", "Corridor")
    Country = apps.get_model("reference", "Country")
    Currency = apps.get_model("reference", "Currency")
    FxMidRate = apps.get_model("fx", "FxMidRate")
    ProviderQuote = apps.get_model("remittance", "ProviderQuote")
    ProviderQuote.objects.filter(corridor__send_country_id="CA").delete()
    for corridor in Corridor.objects.filter(send_country_id="CA"):
        corridor.providers.clear()
    Corridor.objects.filter(send_country_id="CA").delete()
    Country.objects.filter(code="CA").delete()
    FxMidRate.objects.filter(base_id="CAD").delete()
    FxMidRate.objects.filter(quote_id="CAD").delete()
    Currency.objects.filter(code="CAD").delete()


class Migration(migrations.Migration):
    dependencies = [
        ("reference", "0005_african_currencies"),
        ("fx", "0001_initial"),
        ("remittance", "0001_initial"),
    ]

    operations = [migrations.RunPython(add, remove)]
