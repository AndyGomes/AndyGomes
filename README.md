- 👋 Hi, I’m @AndyGomes
- 👀 I’m interested in startups & innovation
- 🌱 I’m currently learning several technologies simultaneously
- 💞️ I’m looking to collaborate on solution design
- 📫 How to reach me, connect and send me a message https://www.linkedin.com/in/andygomes/

## Lotte hotel scraper

This repo now includes a Python utility (`sitescraping/lotte_scraper.py`) that scrapes a hotel website and generates SQL statements for the Lotte booking schema. The output uses Postgres upserts, so you can run the script to seed an empty database (it emits `INSERT`s) or refresh an existing one (it emits `UPDATE`s via `ON CONFLICT`). A lightweight cache file tracks previously seen rooms and marks missing ones as sold out on subsequent runs.

### Quick start

1. Run the scraper from the `sitescraping` directory, pointing it at an HTML source (or JSON when available) that lists the hotel’s rooms. Only the source is required—the scraper will infer the hotel code, name, and base URL from the link:

   ```bash
   python sitescraping/lotte_scraper.py \
       --source https://example.com/hotel/lotte-nyc/rooms/ \
       --output-sql ./lotte_seed.sql
   ```

   You can still override `--hotel-code`, `--hotel-name`, or `--base-url` if you want specific values.

2. Execute the generated SQL against your Postgres database:

   ```bash
   psql "$DATABASE_URL" -f lotte_seed.sql
   ```

Re-run the script after room availability changes. It will emit idempotent SQL that updates rates, availability, amenities, and images while marking removed room codes as sold out.
