# Martin Harness POS PayFacto Terminal

Adds PayFacto as an Odoo POS payment terminal option.

Built against a PAX A80 running PayFacto in semi-integrated mode. The
settings you need off your own terminal are:

- Provider/app: PayFacto
- Device model: e.g. A80
- Serial number: read off the terminal
- TPV Client: from PayFacto
- Connection address: the PayFacto cloud terminal host (default `terminal.payfacto.cloud`)
- Connection port: default `7070`
- Mode: Semi-integrated

After installing the module, create or edit a POS payment method and set Payment Terminal to PayFacto. Enter your own TPV Client, terminal serial, address and port — nothing here is pre-filled with a working account.

Current builds call the 360 Payments / eConduit API (`runTransaction` / `checkStatus`) against a configurable base URL. The older PayFacto cloud TPV sale and cancel paths remain as configurable legacy fields; ask PayFacto / 360 Payments for the contract that matches your account.

Note the refund passcode in `wizards/payfacto_signed_counter_sale.py`. It ships as `000000` and is the only gate on putting a refund through the terminal — set your own before going live.
