# pgmultiplex

Share the Yaesu FTDX101MP's one RS-232C CAT port among the 4O3A Power Genius XL,
the Tuner Genius XL and, if wanted, logging software. It runs on the shack's
Windows 11 PC with a USB-to-4×RS-232 adapter.

```
 FTDX101MP RS-232C ── straight F/F ── hub port 1 ─┐
                                                   │  pgmultiplex.py (Windows PC)
 PGXL CAT A ──────── null modem F/F ─ hub port 2 ─┤
 TGXL CAT A ──────── null modem F/F ─ hub port 3 ─┤
 (spare)                               hub port 4 ─┘
```

To each 4O3A box the mux looks like the radio. Every query goes to the radio in
turn and its reply goes back only to the box that asked. When both boxes ask
for the same thing (`FA;`) at about the same time, the radio is asked once.
Anything the radio sends unprompted goes to every box.

## Try this first: the network band sync

The guides say the TGXL follows the PGXL over the LAN once it is told where the
amp is. Check these before rewiring:

1. **Firmware:** PGXL 3.8.4 or later and TGXL 1.1.20 or later. FlexRadio
   support gave these versions for "one CAT connection to the amp".
2. **TGXL utility > Genius Integration:** tick **Power Genius** and enter the
   PGXL's IP address.
3. **Give the PGXL a static IP or a DHCP reservation.** If the address the TGXL
   was told changes, the sync stops silently.
4. Both units on the same subnet, with no Wi-Fi client isolation between them.
5. **PGXL band data source:** set it to **CAT** for the port the radio is on,
   not AUTO.

If that works, you don't need this program. If it doesn't, carry on.

## Wiring

All three devices use only pins 2, 3 and 5 of their DB9. The radio transmits
on pin 2. The PGXL and TGXL transmit on pin 3, the same way a PC port does. So:

| Link | Cable |
|---|---|
| Hub port ↔ radio RS-232C | **Straight-through** DB9. The cable now between the radio and the PGXL fits. |
| Hub port ↔ PGXL CAT A | **Null modem** (2↔3 crossed, 5↔5) |
| Hub port ↔ TGXL CAT A | **Null modem** |

Both 4O3A boxes and almost all USB serial hubs have **male** DB9s, so the
cables are female-to-female. Check your hub. A straight F/F cable plus a null
modem adapter also works.

Keep the **PTT lines** hardwired as they are now. Both manuals require a PTT
line from Yaesu radios; CAT only carries frequency and mode.

## Settings

**Radio:** OPERATION SETTING > GENERAL:

- TUNER/232C SELECT = RS232C
- 232C RATE = 9600

**PGXL, CAT/CI-V tab:** CAT A enabled, Yaesu_2, 9600, 8N1 or 8N2. Band data
source for port A = CAT.

**TGXL, CAT/CI-V tab:** port A, Yaesu, 9600. If it keeps taking the PGXL
network source over CAT, untick Power Genius under Genius Integration.

Each link is a separate serial line, so the TGXL doesn't have to use the
radio's baud rate. Set each `[[client]]` block to match that device.

## Install (Windows 11)

1. Install Python 3.11 or later from python.org (tick "Add to PATH").
2. Copy this folder to the PC, for example `C:\pgmultiplex`.
3. `py -m pip install -r requirements.txt`
4. Plug in the hub, then run `py pgmultiplex.py --list-ports` to see its four
   COM numbers. Unplug one cable at a time to work out which is which. Windows
   keeps the numbers as long as the hub stays in the same USB socket.
5. Copy `pgmultiplex.example.toml` to `pgmultiplex.toml` and set the ports.
6. Close anything else that has these COM ports open. Windows lets only one
   program open a port.
7. `py pgmultiplex.py -v`

## Checking it works

With `-v`, every exchange is logged:

```
12:01:02.114 DEBUG   PGXL > FA;
12:01:02.131 DEBUG   PGXL > radio FA; < FA014250000; (16 ms)
12:01:02.140 DEBUG   TGXL > FA;
12:01:02.140 DEBUG   TGXL > FA; (cache) < FA014250000;
```

- **No `PGXL >` or `TGXL >` lines:** that box isn't talking. Check the null
  modem, the port's CAT enable and its baud rate. If a box only listens and
  never asks, set `[poll] commands = ["FA;", "MD0;"]` and the mux will send it
  the frequency and mode.
- **`radio did not answer`:** the radio link is wrong. Check the straight
  cable, TUNER/232C SELECT and 232C RATE.
- **TGXL shows a tenth of the frequency (361.500 for 3615.000):** older TGXL
  firmware misreads the 9-digit FA reply. Update the TGXL firmware.

A stats line is logged every 5 minutes: radio queries, cache hits, merged
requests, timeouts.

## Start with Windows

Edit the paths in `run-pgmultiplex.bat`. Then press Win+R, type
`shell:startup`, and put a shortcut to the .bat in that folder. The log goes
to `pgmultiplex.log`. The program reopens any port that drops out (hub
unplugged, radio switched off) every 2 seconds, so it can be left running.

## Adding logging software

To share the radio with N1MM, WSJT-X or the like, install com0com and create a
virtual pair (for example COM20↔COM21). Add a `[[client]]` for COM20 and point
the software at COM21. The fourth hub port can feed another physical device in
the same way.

## Tests

`python -m pytest tests` runs the mux against a simulated radio and two
simulated boxes on pseudo-terminals (macOS or Linux).
