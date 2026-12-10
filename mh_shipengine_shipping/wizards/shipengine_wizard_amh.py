from odoo import _, api, fields, models


class MhShipEngineWizard(models.TransientModel):
    """Surface the customer's Tags and Shipping Note on the ShipEngine wizard,
    read from the wizard's sale order, so the shipper sees them while rating.

    Also converts the auto-estimated package weight from Odoo's product-weight
    unit (pounds) into the company's configured ShipEngine weight unit, and
    exposes the active weight / dimension units so the wizard can label them."""

    _inherit = "mh.shipengine.wizard"

    amh_partner_tag_ids = fields.Many2many(
        "res.partner.category",
        string="Customer Tags",
        compute="_compute_amh_customer_bits",
    )
    amh_shipping_note = fields.Char(
        string="Shipping Note",
        compute="_compute_amh_customer_bits",
    )

    mh_weight_unit = fields.Selection(
        related="company_id.mh_shipengine_weight_unit",
        string="ShipEngine Weight Unit",
        readonly=True,
    )
    mh_dimension_unit = fields.Selection(
        related="company_id.mh_shipengine_dimension_unit",
        string="ShipEngine Dimension Unit",
        readonly=True,
    )
    mh_units_hint = fields.Char(
        string="Units",
        compute="_compute_mh_units_hint",
    )

    @api.depends("sale_order_id")
    def _compute_amh_customer_bits(self):
        Category = self.env["res.partner.category"]
        for wizard in self:
            partner = wizard.sale_order_id.partner_id if wizard.sale_order_id else False
            commercial = partner.commercial_partner_id if partner else False
            wizard.amh_partner_tag_ids = partner.category_id if partner else Category
            wizard.amh_shipping_note = (
                (getattr(commercial, "x_studio_shipping_note", "") or "") if commercial else ""
            )

    @api.depends("company_id")
    def _compute_mh_units_hint(self):
        for wizard in self:
            company = wizard.company_id
            if not company:
                wizard.mh_units_hint = ""
                continue
            dim_label = company._mh_shipengine_dimension_uom_label() or ""
            weight_label = company._mh_shipengine_weight_uom_label() or ""
            odoo_label = company._mh_shipengine_odoo_weight_uom_label() or ""
            note = ""
            if odoo_label and weight_label and odoo_label != weight_label:
                note = _(" — estimated weight auto-converted from %s") % odoo_label
            wizard.mh_units_hint = _(
                "Dimensions in %(dim)s, weight in %(weight)s%(note)s."
            ) % {"dim": dim_label, "weight": weight_label, "note": note}

    @api.model
    def default_get(self, fields_list):
        res = super().default_get(fields_list)
        order = self.env["sale.order"].browse(
            self.env.context.get("default_sale_order_id")
        )
        if order and order.exists() and res.get("package_line_ids"):
            saved = order.mh_shipengine_package_ids
            # The base default_get restores SAVED packages verbatim (already in
            # the ShipEngine unit) when any of them were entered manually; only
            # the fresh auto-estimate branch produces a pound weight that needs
            # converting. Mirror that same condition so we never double-convert.
            restored = bool(saved and any(package.mh_manual for package in saved))
            if not restored:
                company = order.company_id
                for command in res["package_line_ids"]:
                    if (
                        isinstance(command, (list, tuple))
                        and len(command) == 3
                        and command[0] == 0
                        and isinstance(command[2], dict)
                        and not command[2].get("mh_manual")
                        and "weight" in command[2]
                    ):
                        command[2]["weight"] = company._mh_shipengine_weight_to_setting(
                            command[2].get("weight") or 0.0
                        ) or 1.0
        return res

    def _mh_shipengine_default_package_weight(self):
        raw = super()._mh_shipengine_default_package_weight()
        company = self.sale_order_id.company_id
        if not company:
            return raw
        return company._mh_shipengine_weight_to_setting(raw) or 1.0

    def _mh_shipengine_current_shipping_is_our_choice(self):
        """True when the order's current shipping line is a delivery method where
        the customer left the service up to us ("We Determine and Charge the
        Bestway"). Matched on the shipping line's text rather than on
        order.carrier_id, because carrier_id is not always updated once a
        ShipEngine rate has been applied over the original method."""
        self.ensure_one()
        current_key = self._mh_shipengine_normalize_shipping_service_name(
            self.customer_shipping_line_name
        )
        if not current_key:
            return False

        carriers = self.env["delivery.carrier"].sudo().with_context(
            active_test=False
        ).search([("mh_skip_service_change_warning", "=", True)])

        for carrier in carriers:
            carrier_key = self._mh_shipengine_normalize_shipping_service_name(carrier.name)
            if carrier_key and (
                current_key == carrier_key or current_key.startswith(carrier_key + " ")
            ):
                return True
        return False

    def _mh_shipengine_rate_change_warning_action(self, rate, action_type):
        # The customer already told us to determine the service, so picking a
        # rate is not a "service change" - apply / print without the popup.
        self.ensure_one()
        if self._mh_shipengine_current_shipping_is_our_choice():
            return False
        return super()._mh_shipengine_rate_change_warning_action(rate, action_type)
