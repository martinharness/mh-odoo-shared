from odoo import _, fields, models


class ResCompany(models.Model):
    _inherit = "res.company"

    mh_shipengine_enabled = fields.Boolean(
        string="Use MH Shipping",
        default=False,
    )
    mh_shipengine_weight_unit = fields.Selection(
        [
            ("pound", "Pounds"),
            ("kilogram", "Kilograms"),
            ("ounce", "Ounces"),
            ("gram", "Grams"),
        ],
        string="Weight Unit",
        default="pound",
        required=True,
    )
    mh_shipengine_dimension_unit = fields.Selection(
        [
            ("inch", "Inches"),
            ("centimeter", "Centimeters"),
        ],
        string="Dimension Unit",
        default="inch",
        required=True,
    )

    mh_shipengine_carrier_ids = fields.One2many(
        "mh.shipengine.carrier",
        "company_id",
        string="Carriers",
    )

    mh_shipengine_service_ids = fields.One2many(
        "mh.shipengine.service",
        "company_id",
        string="Services",
    )

    def _mh_shipengine_is_configured(self):
        self.ensure_one()
        return bool(self.mh_shipengine_enabled)

    def _mh_shipengine_website_delivery_name(self, service):
        """Clean customer-facing delivery method names for checkout."""
        self.ensure_one()

        carrier_code = (service.carrier_code or "").strip().lower()
        service_name = (service.name or service.service_code or "").strip()

        if carrier_code == "canada_post":
            return "Canada Post - %s" % service_name

        return service_name or "Shipping"

    def _mh_shipengine_get_or_create_shipping_product(self):
        self.ensure_one()

        Product = self.env["product.product"].sudo()
        Template = self.env["product.template"].sudo()

        product = Product.search([("default_code", "=", "MH-SHIPENGINE-SHIPPING")], limit=1)
        if product:
            return product

        vals = {
            "name": "Shipping",
            "sale_ok": True,
            "purchase_ok": False,
            "default_code": "MH-SHIPENGINE-SHIPPING",
        }

        if "type" in Template._fields:
            vals["type"] = "service"
        if "detailed_type" in Template._fields:
            vals["detailed_type"] = "service"
        if "invoice_policy" in Template._fields:
            vals["invoice_policy"] = "order"

        template = Template.create(vals)
        return template.product_variant_id

    def action_mh_shipengine_sync_website_delivery_methods(self):
        self.ensure_one()

        DeliveryCarrier = self.env["delivery.carrier"].sudo().with_context(active_test=False)
        product = self._mh_shipengine_get_or_create_shipping_product()

        all_services = self.env["mh.shipengine.service"].sudo().with_context(active_test=False).search([
            ("company_id", "=", self.id),
        ])
        enabled_services = all_services.filtered(
            lambda s: s.active
            and s.include_in_rate_shop
            and s.show_on_website
            and s.carrier_id.active
            and s.carrier_id.include_in_rate_shop
        )

        synced = 0
        disabled = 0

        for service in all_services:
            existing = service.website_delivery_carrier_id
            if not existing:
                existing = DeliveryCarrier.search([
                    ("delivery_type", "=", "mh_shipengine"),
                    ("mh_shipengine_service_id", "=", service.id),
                ], limit=1)

            if service in enabled_services:
                vals = {
                    "name": self._mh_shipengine_website_delivery_name(service),
                    "delivery_type": "mh_shipengine",
                    "product_id": product.id,
                    "company_id": self.id,
                    "mh_shipengine_service_id": service.id,
                    "active": True,
                }

                if "website_published" in DeliveryCarrier._fields:
                    vals["website_published"] = True
                if "is_published" in DeliveryCarrier._fields:
                    vals["is_published"] = True
                if "fixed_price" in DeliveryCarrier._fields:
                    vals["fixed_price"] = 0.0

                if existing:
                    existing.write(vals)
                    carrier = existing
                else:
                    carrier = DeliveryCarrier.create(vals)

                service.write({"website_delivery_carrier_id": carrier.id})
                synced += 1
            elif existing and existing.active:
                vals = {"active": False}
                if "website_published" in DeliveryCarrier._fields:
                    vals["website_published"] = False
                if "is_published" in DeliveryCarrier._fields:
                    vals["is_published"] = False
                existing.write(vals)
                disabled += 1

        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": _("Website Shipping Synced"),
                "message": _("%(synced)s website delivery method(s) synced, %(disabled)s disabled.")
                % {"synced": synced, "disabled": disabled},
                "type": "success",
                "sticky": False,
            },
        }
