from odoo import api, fields, models


class MhShipEngineCarrier(models.Model):
    _name = "mh.shipengine.carrier"
    _description = "Martin Harness ShipEngine Carrier"
    _order = "carrier_code, name"

    active = fields.Boolean(default=True)
    company_id = fields.Many2one(
        "res.company",
        required=True,
        default=lambda self: self.env.company,
        ondelete="cascade",
    )

    name = fields.Char(required=True)
    include_in_rate_shop = fields.Boolean(
        string="Use in Rate Shop",
        default=False,
    )

    shipengine_carrier_id = fields.Char(
        string="ShipEngine Carrier ID",
        required=True,
        index=True,
    )
    carrier_code = fields.Char(string="Carrier Code")
    account_number = fields.Char(string="Account Number")
    nickname = fields.Char(string="Nickname")

    service_count = fields.Integer(string="Service Count", readonly=True)
    services_json = fields.Text(string="Services JSON", readonly=True)
    raw_json = fields.Text(string="Raw ShipEngine JSON", readonly=True)
    last_sync_date = fields.Datetime(string="Last Sync", readonly=True)

    service_ids = fields.One2many(
        "mh.shipengine.service",
        "carrier_id",
        string="Services",
    )

    @api.onchange("include_in_rate_shop")
    def _onchange_include_in_rate_shop(self):
        for carrier in self:
            if not carrier.include_in_rate_shop:
                carrier.service_ids.update({
                    "include_in_rate_shop": False,
                    "show_on_website": False,
                })

    def write(self, vals):
        res = super().write(vals)

        if (
            "include_in_rate_shop" in vals
            and vals.get("include_in_rate_shop") is False
            and not self.env.context.get("mh_skip_service_sync")
        ):
            self.mapped("service_ids").with_context(mh_skip_carrier_sync=True).write({
                "include_in_rate_shop": False,
                "show_on_website": False,
            })

        return res
