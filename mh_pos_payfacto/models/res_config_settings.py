from odoo import fields, models


class ResConfigSettings(models.TransientModel):
    _inherit = "res.config.settings"

    module_mh_pos_payfacto = fields.Boolean(string="PayFacto / 360 Payments")
