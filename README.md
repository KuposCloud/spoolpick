# Spoolpick

Spool tracking for Bambu Lab printers, on top of [Spoolman](https://github.com/Donkie/Spoolman).
It works alongside SpoolmanSync and [ha-bambulab](https://github.com/greghesp/ha-bambulab):
SpoolmanSync tracks usage per print; spoolpick makes sure every tray has the right spool and nothing goes untracked.

- **Links rolls to Spoolman spools.** A tagged Bambu roll with one clear match is linked by itself. Anything else
  (several matches, third-party rolls, rolls not in Spoolman) gets a notification and a one-tap choice.
- **Adds rolls to Spoolman** from SpoolmanDB or by hand.
- **Mid-print run-outs:** the replacement roll is linked during the print; afterwards the usage is split
  across the rolls and the empty one is archived.
- **After every print:** grams nobody was charged for get a "which roll?" card.
- **Notifications** through Home Assistant: silent when it's only telling you, a normal alert when it needs you,
  with a picture of a spool in the roll's colour.
- **Home Assistant card** showing your trays as spools, with fill rings, and everything above as buttons.

## Parts

| Folder | What | Runs on |
|---|---|---|
| `server/` | The spoolpick service (Python, standard library only) | Next to Spoolman, e.g. in Docker |
| `custom_components/spoolpick/` | Home Assistant integration + the Spoolpick card | Home Assistant (install with HACS) |

## Server

```sh
cd server
cp .env.example .env      # fill it in, chmod 600
docker compose up -d
```

Start with `DRY_RUN=1`: it decides and logs, but writes nothing to Spoolman. The page at `http://<host>:8088`
shows what it would do.

It needs a Home Assistant token (a non-admin user is enough) to read the ha-bambulab tray sensors and to call
your notification script. The script should accept `title`, `message`, `url`, `tag`, `image` and `level`
(`passive` / `active`).

**Keep it on your local network.** The page has no login. If you want notification pictures to load away from home,
publish only `/spool/<hex>.png` (for example a Cloudflare Tunnel route with a path rule); spoolpick also refuses
anything else on requests that arrive through a proxy.

## Home Assistant

1. HACS → ⋮ → Custom repositories → add this repo as an **Integration**.
2. Install **Spoolpick**, restart Home Assistant.
3. Settings → Devices & services → Add integration → **Spoolpick**, and enter the server's address.
4. Add the card to a dashboard:

```yaml
type: custom:spoolpick-card
entity: sensor.spoolpick_status
```

There's also a printer card (job, cover picture, temperatures, fans, AMS climate, hotend rack) for ha-bambulab printers:

```yaml
type: custom:spoolpick-printer-card
printer: living_room_my_printer   # optional; found automatically if you have one printer
```

The integration also gives you one sensor per tray (grams left) and actions such as `spoolpick.link`,
`spoolpick.weigh`, `spoolpick.archive` and `spoolpick.add_roll` for automations.
