import logging

from odoo import _, fields, models
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)


class DeliveryCarrier(models.Model):
    _inherit = "delivery.carrier"

    delivery_type = fields.Selection(
        selection_add=[("mh_shipengine", "MH Shipping")],
        ondelete={"mh_shipengine": "set default"},
    )

    mh_shipengine_service_id = fields.Many2one(
        "mh.shipengine.service",
        string="MH Shipping Service",
        copy=False,
    )
    mh_quote_shipping_later = fields.Boolean(
        string="Quote Shipping Later",
        help=(
            "Show this delivery method on the website with a custom label instead "
            "of Free. Use this for Best Way / billed-later shipping workflows."
        ),
    )
    mh_quote_shipping_later_label = fields.Char(
        string="Website Shipping Label",
        default="To be confirmed",
        help="Website text shown instead of Free when Quote Shipping Later is enabled.",
    )
    mh_allowed_partner_category_ids = fields.Many2many(
        "res.partner.category",
        "mh_delivery_carrier_allowed_partner_category_rel",
        "carrier_id",
        "category_id",
        string="Allowed Customer Tags",
        help="If set, only contacts with at least one of these tags can use this delivery method.",
    )
    mh_excluded_partner_category_ids = fields.Many2many(
        "res.partner.category",
        "mh_delivery_carrier_excluded_partner_category_rel",
        "carrier_id",
        "category_id",
        string="Excluded Customer Tags",
        help="Contacts with any of these tags cannot use this delivery method.",
    )

    # Minimum package weight (in the company's configured weight unit) used
    # when the cart-computed weight is very low. Carriers reject sub-minimum
    # parcels and return no rates at all, so a featherweight order (for example a
    # single foot of light rope) must still be floored to a shippable minimum.
    MH_MIN_PACKAGE_WEIGHT = 0.25

    def _mh_partner_tags_for_delivery(self, partner):
        tags = self.env["res.partner.category"]
        if not partner:
            return tags
        partner = partner.sudo()
        tags |= partner.category_id
        if partner.commercial_partner_id:
            tags |= partner.commercial_partner_id.category_id
        if partner.parent_id:
            tags |= partner.parent_id.category_id
        return tags

    def _mh_matches_partner_tag_rules(self, partner):
        self.ensure_one()
        partner_tags = self._mh_partner_tags_for_delivery(partner)

        if self.mh_excluded_partner_category_ids & partner_tags:
            return False

        if self.mh_allowed_partner_category_ids and not (self.mh_allowed_partner_category_ids & partner_tags):
            return False

        return True

    def _match_address(self, partner):
        matched = super()._match_address(partner)
        if not matched:
            return matched
        return self._mh_matches_partner_tag_rules(partner)

    def _mh_qualified_partner_domain(self):
        self.ensure_one()
        domain = [("active", "=", True)]

        allowed_ids = self.mh_allowed_partner_category_ids.ids
        excluded_ids = self.mh_excluded_partner_category_ids.ids

        if allowed_ids:
            domain += [
                "|",
                ("category_id", "in", allowed_ids),
                ("commercial_partner_id.category_id", "in", allowed_ids),
            ]

        if excluded_ids:
            domain += [
                ("category_id", "not in", excluded_ids),
                ("commercial_partner_id.category_id", "not in", excluded_ids),
            ]

        return domain

    def action_mh_view_qualified_contacts(self):
        self.ensure_one()
        return {
            "type": "ir.actions.act_window",
            "name": _("Qualified Contacts for %s") % self.name,
            "res_model": "res.partner",
            "view_mode": "list,form",
            "domain": self._mh_qualified_partner_domain(),
            "context": {"search_default_customer": 1},
        }

    def rate_shipment(self, order):
        self.ensure_one()
        if self.delivery_type == "mh_shipengine":
            return self.mh_shipengine_rate_shipment(order)
        return super().rate_shipment(order)

    def mh_shipengine_rate_shipment(self, order):
        """Website / backend live rate for one delivery method (one MH Shipping service)."""
        self.ensure_one()

        service = self.mh_shipengine_service_id
        if not service:
            return self._mh_shipengine_rate_error(_("This delivery method is not linked to an MH Shipping service."))

        company = order.company_id or service.company_id or self.company_id or self.env.company

        if not company._mh_shipengine_is_configured():
            return self._mh_shipengine_rate_error(_("Rate unavailable: MH Shipping is turned off on the company."))

        if not service.include_in_rate_shop or not service.show_on_website:
            return self._mh_shipengine_rate_error(_("This service is not enabled for website checkout."))

        ship_to = order.partner_shipping_id or order.partner_id
        ship_from = order.warehouse_id.partner_id if getattr(order, "warehouse_id", False) else company.partner_id

        missing = []
        for label, partner in ((_("Ship From"), ship_from), (_("Ship To"), ship_to)):
            if not partner or not partner.street or not partner.city or not partner.zip or not partner.country_id:
                missing.append(label)

        if missing:
            return self._mh_shipengine_rate_error(
                _("Address is incomplete for: %s") % ", ".join(missing)
            )

        package_payload = self._mh_shipengine_packages_for_order(order, company)
        if not package_payload:
            return self._mh_shipengine_rate_error(_("No shippable package could be calculated for this order."))

        try:
            rate_request = company._mh_shiptime_rate_request(ship_from.sudo(), ship_to.sudo(), package_payload)
            quotes, messages = company._mh_shiptime_get_quotes(rate_request)
        except UserError as exc:
            # "Rate unavailable" is one of the phrases the checkout script
            # (checkout_delivery_sort.js) uses to hide a method with no rate.
            return self._mh_shipengine_rate_error(_("Rate unavailable: %s") % exc)

        matching = [
            quote for quote in quotes
            if quote["service_code"] == service.service_code
            and (
                quote["carrier_id"] == service.carrier_id.shipengine_carrier_id
                or quote["carrier_code"] == service.carrier_code
            )
        ]

        if not matching:
            _logger.info(
                "No courier rate for %s (%s). Messages: %s",
                service.name, service.service_code, messages,
            )
            return self._mh_shipengine_rate_error(
                _("No rate available for %s.") % service.name
            )

        best = min(matching, key=lambda q: q["amount"])
        carrier_amount = best["amount"]

        rate_currency = self.env["res.currency"].search([("name", "=", best["currency"])], limit=1)
        if rate_currency and rate_currency != order.currency_id:
            carrier_amount = rate_currency._convert(
                carrier_amount,
                order.currency_id,
                company,
                fields.Date.context_today(self),
            )

        handling = service.website_handling_charge or 0.0
        total = carrier_amount + handling

        # If this carrier is already selected on the order, keep useful details on the SO.
        if order.carrier_id == self:
            order.sudo().write({
                "mh_shipengine_selected_rate_id": best["rate_id"],
                "mh_shipengine_selected_carrier_code": best["carrier_code"],
                "mh_shipengine_selected_carrier_id": best["carrier_id"],
                "mh_shipengine_selected_service_code": best["service_code"],
                "mh_shipengine_selected_service_name": best["service_name"],
                "mh_shipengine_selected_shipengine_amount": carrier_amount,
                "mh_shipengine_handling_charge": handling,
                "mh_shipengine_selected_amount": total,
                "mh_shipengine_selected_rated_at": fields.Datetime.now(),
            })

        return {
            "success": True,
            "price": total,
            # carrier_price is required by Odoo's delivery consumers (e.g. the
            # backend choose.delivery.carrier wizard reads vals['carrier_price']).
            # We have no free_over rule, so carrier_price == price.
            "carrier_price": total,
            "error_message": False,
            "warning_message": False,
        }

    def _mh_shipengine_rate_error(self, message):
        return {
            "success": False,
            "price": 0.0,
            "error_message": message,
            "warning_message": False,
        }

    def _mh_shipengine_packages_for_order(self, order, company):
        packages = []

        if order.mh_shipengine_package_ids:
            for package in order.mh_shipengine_package_ids:
                packages.append({
                    "weight": {
                        "value": package.weight,
                        "unit": company.mh_shipengine_weight_unit,
                    },
                    "dimensions": {
                        "unit": company.mh_shipengine_dimension_unit,
                        "length": package.length,
                        "width": package.width,
                        "height": package.height,
                    },
                })

            return packages

        total_weight = 0.0
        for line in order.order_line:
            if line.display_type:
                continue
            if order.mh_shipengine_shipping_line_id and line == order.mh_shipengine_shipping_line_id:
                continue
            if line.product_id and line.product_id.type == "service":
                continue
            # product_qty is the quantity in the product's reference UoM, so a
            # line sold as "100 ft" (a pack UoM) contributes 100 * per-foot
            # weight. Using product_uom_qty here counted the pack as a single
            # unit and undercounted the parcel ~100x. This matches the wizard's
            # own weight logic (_mh_shipengine_estimated_weight).
            total_weight += (line.product_id.weight or 0.0) * line.product_qty

        # Never send a near-zero (or zero) weight: carriers reject sub-minimum
        # parcels and return no rates. Floor to a small realistic minimum so
        # light orders still get shipping options at checkout.
        if total_weight < self.MH_MIN_PACKAGE_WEIGHT:
            total_weight = self.MH_MIN_PACKAGE_WEIGHT

        return [{
            "weight": {
                "value": total_weight,
                "unit": company.mh_shipengine_weight_unit,
            },
            "dimensions": {
                "unit": company.mh_shipengine_dimension_unit,
                "length": 12.0,
                "width": 8.0,
                "height": 6.0,
            },
        }]

    def send_shipping(self, pickings):
        if self.delivery_type == "mh_shipengine":
            # Labels are intentionally created later from our shipping wizard.
            return []
        return super().send_shipping(pickings)

    def cancel_shipment(self, picking):
        if self.delivery_type == "mh_shipengine":
            return True
        return super().cancel_shipment(picking)
