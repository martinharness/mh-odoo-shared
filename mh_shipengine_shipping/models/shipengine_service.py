from odoo import api, fields, models


class MhShipEngineService(models.Model):
    _name = "mh.shipengine.service"
    _description = "Martin Harness ShipEngine Service"
    _order = "carrier_code, name, service_code"

    active = fields.Boolean(default=True)

    company_id = fields.Many2one(
        "res.company",
        required=True,
        index=True,
        ondelete="cascade",
    )

    currency_id = fields.Many2one(
        "res.currency",
        related="company_id.currency_id",
        readonly=True,
    )

    carrier_id = fields.Many2one(
        "mh.shipengine.carrier",
        string="Carrier Account",
        required=True,
        index=True,
        ondelete="cascade",
    )

    include_in_rate_shop = fields.Boolean(
        string="Use in Rate Shop",
        default=False,
    )

    show_on_website = fields.Boolean(
        string="Show on Website",
        default=False,
    )

    website_handling_charge = fields.Monetary(
        string="Website Handling",
        currency_field="currency_id",
        default=0.0,
    )

    website_delivery_carrier_id = fields.Many2one(
        "delivery.carrier",
        string="Website Delivery Method",
        copy=False,
        readonly=True,
    )

    name = fields.Char(required=True)
    service_code = fields.Char(required=True, index=True)
    carrier_code = fields.Char(string="Carrier Code", index=True)
    raw_json = fields.Text(string="Raw Service JSON", readonly=True)
    last_sync_date = fields.Datetime(string="Last Sync", readonly=True)

    @api.onchange("include_in_rate_shop", "show_on_website")
    def _onchange_include_in_rate_shop(self):
        for service in self:
            if service.show_on_website:
                service.include_in_rate_shop = True
            if service.include_in_rate_shop and service.carrier_id:
                service.carrier_id.include_in_rate_shop = True

    @api.model_create_multi
    def create(self, vals_list):
        records = super().create(vals_list)
        records._mh_sync_parent_carriers()
        return records

    def write(self, vals):
        res = super().write(vals)
        if not self.env.context.get("mh_skip_carrier_sync"):
            self._mh_sync_parent_carriers()
        return res

    def _mh_sync_parent_carriers(self):
        enabled_records = self.filtered(
            lambda s: (s.include_in_rate_shop or s.show_on_website) and s.carrier_id
        )
        if enabled_records:
            enabled_records.mapped("carrier_id").with_context(mh_skip_service_sync=True).write({
                "include_in_rate_shop": True,
            })
