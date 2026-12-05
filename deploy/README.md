# Deploying the AFRIMAPESA preview (DigitalOcean + Namecheap)

One server runs everything with Docker Compose. Caddy terminates HTTPS (free Let's Encrypt
certificates), puts a password on the whole site, and routes `/v1`, `/admin`, `/static`,
`/health` to Django and everything else to Next.js.

```
Internet ──443──> Caddy ──> web (Next.js :3000)
                        └─> api (Django/gunicorn :8000) ──> db (Postgres + TimescaleDB), redis
```

## 1. Create the droplet (DigitalOcean)

- **Create → Droplets**, region **London (LON1)**, image **Ubuntu 24.04 LTS**.
- Plan: **Basic → Regular SSD → 2 GB RAM / 1 vCPU / 50 GB** (\$12/month). Smaller plans
  run out of memory building the frontend.
- **Authentication: SSH key** (not password). On your PC: `ssh-keygen -t ed25519`, then
  paste the contents of `~/.ssh/id_ed25519.pub` into DigitalOcean.
- Enable **weekly backups**.
- Note the droplet's **public IPv4** address.

## 2. Point the domain at it (Namecheap)

Droplet: **138.68.157.253**. `afrimapesa.com` uses Namecheap **hosting** nameservers
(`dns1/dns2.namecheaphosting.com`), so its DNS records live in the hosting account's
**cPanel → Zone Editor** (not the domain's "Advanced DNS" tab, which only applies with
Namecheap BasicDNS). Add:

| Type | Name | Value | TTL |
|---|---|---|---|
| A | `preview` | `138.68.157.253` | 300 |

Leave the existing `afrimapesa.com` / `www` records alone: they point at the current
Namecheap hosting. Check it has propagated (a few minutes to an hour):
`nslookup preview.afrimapesa.com 1.1.1.1` must return `138.68.157.253` before step 6,
or Caddy cannot get the HTTPS certificate.

## 3. Prepare the server (once)

```bash
ssh root@138.68.157.253

# Firewall: SSH + web only
ufw allow OpenSSH && ufw allow 80 && ufw allow 443 && ufw --force enable

# 2 GB swap: headroom for the frontend build
fallocate -l 2G /swapfile && chmod 600 /swapfile && mkswap /swapfile && swapon /swapfile
echo '/swapfile none swap sw 0 0' >> /etc/fstab

# Docker
curl -fsSL https://get.docker.com | sh
```

## 4. Get the code

The repos are private. Create a GitHub **fine-grained personal access token** with
read-only **Contents** access to `afrimapesa/backend-app` and `afrimapesa/frontend-app`,
then:

```bash
mkdir -p /opt/afrimapesa && cd /opt/afrimapesa
git clone https://<token>@github.com/afrimapesa/backend-app.git
git clone https://<token>@github.com/afrimapesa/frontend-app.git
```

## 5. Configure

```bash
cd /opt/afrimapesa/backend-app/deploy
cp .env.prod.example .env.prod

# preview password hash (put it in PREVIEW_PASSWORD_HASH, keep the single quotes)
docker run --rm caddy:2-alpine caddy hash-password --plaintext 'choose-a-password'
# secrets for DJANGO_SECRET_KEY and POSTGRES_PASSWORD
openssl rand -base64 48 | tr -d '\n/+='; echo

nano .env.prod   # set DOMAIN=preview.afrimapesa.com, the hash and secrets
chmod 600 .env.prod
```

## 6. Start

```bash
docker compose -f docker-compose.prod.yml --env-file .env.prod up -d --build
docker compose -f docker-compose.prod.yml --env-file .env.prod ps
```

The first build takes several minutes. Open `https://preview.afrimapesa.com`, log in with
`PREVIEW_USER` and the password. Django admin: create a login with

```bash
docker compose -f docker-compose.prod.yml --env-file .env.prod exec api python manage.py createsuperuser
```

## Backups

`/usr/local/bin/afrimapesa-backup` runs nightly at 02:15 (`/etc/cron.d/afrimapesa-backup`) and
keeps 14 days of compressed dumps in `/opt/afrimapesa/backups/` (root only). DigitalOcean's
weekly droplet backups are the second layer.

Restoring a TimescaleDB dump needs Timescale's pre/post restore calls:

```bash
C="docker compose -f docker-compose.prod.yml --env-file .env.prod"
$C stop api sampler
$C exec -T db psql -U afrimapesa -d postgres -c "DROP DATABASE afrimapesa;" -c "CREATE DATABASE afrimapesa;"
$C exec -T db psql -U afrimapesa -d afrimapesa -c "CREATE EXTENSION timescaledb; SELECT timescaledb_pre_restore();"
zcat /opt/afrimapesa/backups/afrimapesa-YYYY-MM-DD.sql.gz | $C exec -T db psql -U afrimapesa -d afrimapesa
$C exec -T db psql -U afrimapesa -d afrimapesa -c "SELECT timescaledb_post_restore();"
$C start api sampler
```

## Updating after new commits

```bash
cd /opt/afrimapesa/frontend-app && git pull
cd /opt/afrimapesa/backend-app && git pull
cd deploy && docker compose -f docker-compose.prod.yml --env-file .env.prod up -d --build
```

Migrations run automatically when the `api` container starts.

Sample articles for the news pages (once, or again to re-date them; removed with `--clear`):

```bash
docker compose -f docker-compose.prod.yml --env-file .env.prod exec api python manage.py seed_sample_articles
```

## Switching on live exchange rates

The `worker` and `beat` containers run the mid-market FX feeds on a schedule. A feed runs
only when its key is in `.env.prod`:

| Feed | Key | Gives |
|---|---|---|
| Open Exchange Rates | `OPEN_EXCHANGE_RATES_APP_ID` | USD pairs, and the USD legs of every cross rate (enough on its own) |
| ExchangeRate-API | `EXCHANGE_RATE_API_KEY` | EUR pairs (EUR/NGN, ...) |
| CurrencyFreaks | `CURRENCY_FREAKS_API_KEY` | GBP pairs (GBP/NGN, ...), computed from its free-plan USD rates: (USD/NGN) / (USD/GBP) |

Every other pair, including CAD (Canada), is a cross rate through USD:
CAD/NGN = 1/(USD/CAD) x (USD/NGN). EUR and GBP pairs also fall back to the USD cross rate
while their feed has no fresh rate (no key, or the plan refuses the request).

1. Add at least one key. On free plans keep `FX_REFRESH_MINUTES=60` and
   `FX_MID_MAX_AGE_MINUTES=150` (rates are hourly); on a paid plan use 5 and 30.
2. Set `SAMPLER_FLAGS=--quotes-only` so the preview keeps sample *provider quotes*, priced on
   the live rates, and stops writing sample rates.
3. Restart and remove the old sample rates:

```bash
C="docker compose -f docker-compose.prod.yml --env-file .env.prod"
$C up -d --build
$C exec api python manage.py seed_sample_quotes --clear-rates
```

To fill the rate charts with past days at once (one request per day, skipped if already
stored; needs a plan with historical data):

```bash
$C exec api python manage.py backfill_fx_history --dry-run   # shows the days, calls nothing
$C exec api python manage.py backfill_fx_history             # last 90 days
```

Check it worked in Django admin, **Ingestion runs** (one row per feed run, with errors), or:

```bash
$C logs --tail=50 worker
```

## Live provider quotes (Wise)

Wise's prices come from Wise's public quote API (no key, on by default). The `beat`
container runs it every `WISE_REFRESH_MINUTES` (5). Each run quotes every Wise route at 200
and 2,000 in the sending currency (bank-transfer pay-in) and stores the rate, flat fee, %
fee and delivery estimate. Once Wise has real quotes, the sampler stops writing sample
Wise quotes and the compare page shows the real ones. All other providers stay sample
data until their adapters exist.

Each quote is checked against the live mid-market rate, so this needs the FX feed above.
Routes Wise has switched off (Ghana at the moment) are skipped and listed under
"unavailable" in the run's details. To run it once by hand:

```bash
$C exec api python manage.py shell -c "from apps.ingestion.tasks import run_adapter; print(run_adapter('wise'))"
```

To switch it off, set `WISE_QUOTES_ENABLED=false` in `.env.prod` and run `$C up -d`.

## Useful commands

```bash
C="docker compose -f docker-compose.prod.yml --env-file .env.prod"
$C logs -f --tail=100 api        # or web, caddy, db
$C exec api python manage.py import_fx_history /path/in/container.xlsx
$C exec db pg_dump -U afrimapesa afrimapesa | gzip > backup-$(date +%F).sql.gz
```

To copy a file into the api container for import: `docker cp rates.xlsx afrimapesa-api-1:/tmp/`.
