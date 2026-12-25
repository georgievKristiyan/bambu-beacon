# Bambu Beacon

Makes Bambu Lab printers on another subnet or VLAN show up in Bambu Studio on your Linux computer.

Bambu Studio finds printers through local broadcasts, which don't cross networks. Bambu Beacon
repeats that announcement on your computer, and Studio then connects straight to the printer. No
print traffic passes through it.

## Requirements

- Linux, with Docker or Python 3.9 or newer
- Your computer can reach the printer's IP address

## Run it

Run one of these at a time, then open http://localhost:8099.

**Docker**

```sh
git clone https://github.com/georgievKristiyan/bambu-beacon.git
cd bambu-beacon
mkdir -p -m 700 ~/.bambu-beacon
docker compose up -d --build
```

If `id -u` or `id -g` doesn't print 1000, put `BEACON_UID` and `BEACON_GID` in a `.env` file first.

**Standalone**, with [uv](https://docs.astral.sh/uv/)

```sh
uv run app.py
```

Without uv: `pip install -r requirements.txt` in a virtual environment, then `python app.py`.

## Add a printer

- **By IP address:** enter the IP and the access code from the printer's screen. The rest is read
  from the printer, and the page then shows its live status.
- **Same network:** printers that announce themselves are listed automatically.
- **Scan:** searches your network, or a private subnet you enter, up to a /22.

A printer is announced only while it is reachable.

## Settings

Optional environment variables:

| Name | Default | |
|---|---|---|
| `UI_PORT` | `8099` | Port of the web page |
| `TARGET_IP` | `127.0.0.1` | Where Bambu Studio runs |
| `INTERVAL` | `5` | Seconds between announcements |
| `DATA_DIR` | `~/.bambu-beacon` | Where printers are saved (standalone) |

## Security

The web page is only available on your own computer. Access codes are saved unencrypted in
`~/.bambu-beacon/printers.json`, readable only by your user.

## License

[MIT](LICENSE). Unofficial project, not affiliated with or endorsed by Bambu Lab.
