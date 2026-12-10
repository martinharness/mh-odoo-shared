# -*- coding: utf-8 -*-
"""AMH: bill ShipEngine shipping to the existing "SE" product, and keep the
shipping line free of a duplicate "Shipping".

Background
----------
This module originally billed shipping to a product it created itself, coded
``MH-SHIPENGINE-SHIPPING``. AMH consolidated onto their long-standing freight
product (internal reference ``SE``) - the one every ShipEngine website delivery
method already points at. Because the product was looked up by that hard-coded
code, renaming it in the UI made the next rate application spawn a fresh
``MH-SHIPENGINE-SHIPPING`` product (a stray "Shipping" item). Resolving ``SE``
first here is what stops that: the get-or-create finds the SE product and never
recreates the old one. The legacy code stays recognised as a fallback.

Description
-----------
The line description used to read ``Shipping - <service>`` while the product
itself is named "Shipping", so the printed form (product name as the row
heading + this text as the note beneath it) showed "Shipping" twice. The
override below drops the leading "Shipping - ", leaving just the carrier
service ("Purolator Ground") under the "Shipping" heading.

These are additive overrides - a new file, no edits to the existing modules -
and this file is imported last (``wizards`` load after ``models``) so each
``super()`` chains through the original methods.
"""

import re

from odoo import models

# The product ShipEngine bills the shipping charge to. SE is resolved first;
# the original code is kept recognised so any straggler product/line still
# matches.
SHIPPING_PRODUCT_CODE = "SE"
SHIPPING_PRODUCT_CODES = ("SE", "MH-SHIPENGINE-SHIPPING")


class ResCompany(models.Model):
    _inherit = "res.company"

    def _mh_shipengine_get_or_create_shipping_product(self):
        """Resolve the shipping product by internal reference, SE first.

        Replaces the original lookup that was pinned to
        ``MH-SHIPENGINE-SHIPPING`` and recreated that product whenever it could
        not be found.
        """
        self.ensure_one()

        Product = self.env["product.product"].sudo()
        Template = self.env["product.template"].sudo()

        for code in SHIPPING_PRODUCT_CODES:
            product = Product.search([("default_code", "=", code)], limit=1)
            if product:
                return product

        vals = {
            "name": "Shipping",
            "sale_ok": True,
            "purchase_ok": False,
            "default_code": SHIPPING_PRODUCT_CODE,
        }
        if "type" in Template._fields:
            vals["type"] = "service"
        if "detailed_type" in Template._fields:
            vals["detailed_type"] = "service"
        if "invoice_policy" in Template._fields:
            vals["invoice_policy"] = "order"

        template = Template.create(vals)
        return template.product_variant_id


class SaleOrder(models.Model):
    _inherit = "sale.order"

    def _mh_shipengine_shipping_line_name(self, rate_payload=None):
        """Return just the carrier service for the shipping line description.

        The printed form shows the product name ("Shipping") as the row heading
        and this text as the note beneath it, so returning "Shipping - X" here
        printed "Shipping" twice. Drop the leading "Shipping - " so the note is
        the service alone; when there is no service to add, return "" so only
        the heading prints.
        """
        name = super()._mh_shipengine_shipping_line_name(rate_payload=rate_payload)
        if not name:
            return name
        stripped = name.strip()
        low = stripped.lower()
        if low == "shipping":
            return ""
        if low.startswith("shipping - "):
            return stripped[len("shipping - "):].strip()
        return name


class MhShipEngineWizard(models.TransientModel):
    _inherit = "mh.shipengine.wizard"

    def _mh_shipengine_normalize_shipping_service_name(self, name):
        """Normalise shipping-service text for the service-change comparison.

        Same as the base, plus the "[SE] Shipping" heading the consolidated
        product now carries, so re-applying the same service is not read as a
        service change (which would pop the confirm dialog).
        """
        value = (name or "").strip().lower()

        for prefix in [
            "shipping - ",
            "shipping:",
            "[mh-shipengine-shipping] shipping",
            "[se] shipping",
            "loomis_express - ",
            "purolator_ca - ",
            "canada_post - ",
            "ups - ",
        ]:
            if value.startswith(prefix):
                value = value[len(prefix):].strip()

        value = value.replace("_", " ")
        value = re.sub(r"[^a-z0-9]+", " ", value).strip()
        return value
