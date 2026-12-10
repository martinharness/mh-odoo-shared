# MH Shipping (`mh_shipengine_shipping`)

Rate shopping, labels, voids, pickups and website checkout rates straight from
**Purolator, Canada Post, Loomis Express, UPS and DHL Express**, each over its
own API connection, all couriers asked at the same time. Built for a Canadian
shipper on Odoo 19 (Odoo.sh). Depends only on `sale`, `sale_stock`, `stock`,
`delivery` and `website_sale`.

Shared as-is from Aaron Martin Harness Ltd. It runs one shop's shipping every
day, so it carries that shop's habits - read "Shop-specific bits" below before
you install it.

## What it does

- **MH Shipping screen** on the sales order and the delivery: every delivery
  of the order with its label, tracking and billing, the customer's checkout
  choice, the packages, and every courier's rates side by side. *Apply* puts
  the rate (plus handling) on the order; *Apply & Print* also buys the label.
- **Automatic boxes**: the estimated weight is split into boxes of at most
  14 kg, spread evenly. *Reset Weight* rebuilds them. Typed-in packages are
  kept.
- **Website checkout**: real courier rates as delivery methods, cheapest
  rate preselected, non-rate methods (pickup, "we choose", Freight Collect)
  listed below them. Rates load without blocking the page.
- **Freight Collect**: the customer bills their own Purolator, Loomis or UPS
  account (entered at checkout and saved on the contact), or sends a prepaid
  label.
- **Courier extras**: Canada Post and Loomis end-of-day manifests; Loomis,
  Purolator and UPS driver pickups; UPS and Canada Post customs for US and
  international; DHL Express for US and international.
- **Returns**: a return receipt made from a delivery shows in the order's
  deliveries list and can be labelled from the same screen.
- **Rate Log** (*Inventory > Configuration > Rate Log*): every rate request
  and what each courier answered.
- **Shipping Label (4x6)** report for IoT label printers.

## Setup

1. Install the module (*Apps > Update Apps List*, search "MH Shipping"), then
   tick *Use MH Shipping* on the company form's *MH Shipping* tab.
2. Get **your own developer credentials** from each courier you use. Nothing
   in this repository is a working account:
   - Canada Post: Developer Program API key + secret, customer number,
     contract number (optional).
   - Purolator: E-Ship Web Services key + password, billing account.
   - Loomis Express: user id, password and shipper number. Sandbox
     credentials come from Loomis service desk on request; live credentials
     only after their certification.
   - UPS: developer app client id + secret, shipper number.
   - DHL Express: MyDHL API key + secret, account number.
3. *Settings > Companies > (your company) > Courier Connections*: enter them,
   leave the environment on **Test** first, and press **Test Connection** /
   **Test Rates** on each courier.
4. Check the company's address and phone: they are the ship-from on every
   label. (If a contact has no usable phone, a placeholder `555-555-0100` is
   sent - set a real company phone.)
5. Website delivery methods: use *Sync Website Shipping Methods* on the company form to
   create/refresh the courier services you want offered at checkout.

## Settings (system parameters)

*Settings > Technical > System Parameters*, all optional:

| Key | Default | What |
| --- | --- | --- |
| `mh_shipengine_shipping.box_limit_kg` | 14 | Most weight per automatic box |
| `mh_shipengine_shipping.default_handling_charge` | 2.00 | Handling added to a new order's shipping |
| `mh_shipengine_shipping.sfh_handling_charge` | 4.50 | Handling when the order has an `SFH` line |
| `mh_shipengine_shipping.sfh_own_box_kg` | 5 | An SFH package heavier than this gets its own box |
| `mh_shipengine_shipping.max_package_lb` | 50 | Box limit when rating a website cart |

## Shop-specific bits (inert unless you set them up)

- **"Account at HH" / SFH**: customers tagged *Account at HH* get a checkout
  question about adding a package from a partner warehouse (product code
  `SFH`), and an SFH line raises the handling. Without that tag and product
  nothing happens.
- **SFH board weight** is read from model `amh.sfh.entry` when that model
  exists (another, unshared module). Absent, it is skipped.
- **Shipping product**: rates are billed on a product with internal
  reference `SE` if one exists, otherwise one is created.
- **"We choose the service"** delivery methods (tick it on the delivery
  method) skip the service-change warning; one is used as checkout fallback
  when no rate comes back.
- **Hold quotation e-mail** (*Order Received - Quotation to Follow*): edit
  the template text to suit your shop.
- Many technical names still say `shiptime` or `shipengine`: the module began
  on ShipTime / ShipEngine, both since retired. The names were kept so
  existing databases upgrade cleanly; nothing talks to either service.

## Good to know

- ZPL labels are turned into PDF through the public **Labelary** API
  (`api.labelary.com`), which means label contents are sent to that service.
- Loomis's web services are domestic (Canada) only; Purolator and Loomis are
  rated for Canadian shipments only; DHL Express for US and international
  only.
- Canada Post rejects parcels over 200 cm length + girth, so big boxes can
  lose the Canada Post rate.

## License

LGPL-3
