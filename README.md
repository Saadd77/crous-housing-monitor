# CROUS housing monitor

Sends an email when a student residence appears in, or disappears from, a search on [trouverunlogement.lescrous.fr](https://trouverunlogement.lescrous.fr), and a summary every 12 hours.

Rooms go quickly on this site, and refreshing the page by hand all day does not work. Written in July 2026.

## How it works

- Reads the search page every 10 minutes with the Python standard library and extracts the residence numbers.
- Compares them with the last check, saved in a small JSON file, so a restart loses nothing.
- Sends an email for each change. The first run only records the starting point.
- If the page does not look as expected, it reports an error instead of "no housing".

## Run it

```bash
pip install -r requirements.txt
cp .env.example .env    # then fill it in
python3 crous_monitor.py
```

To find your `SEARCH_URL`, search for your area on the site and copy the address of the results page. A sample systemd unit is at the end of `crous_monitor.py`.

## Limits

- It depends on the layout of the CROUS page and on the number `47` in its addresses. If either changes, the script must be updated.
- It only alerts. It does not book anything.
