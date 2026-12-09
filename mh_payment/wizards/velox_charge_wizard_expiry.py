from odoo import fields, models


class MhVeloxChargeWizard(models.TransientModel):
    """Surface the selected card's expiry state on the charge/refund wizard.

    Kept in its own file so the main wizard stays untouched: the wizard form
    just needs something to hang an "this card is dead / nearly dead" banner on.
    """

    _inherit = "mh.velox.charge.wizard"

    mh_card_expiry_status = fields.Selection(
        related="token_id.mh_card_expiry_status",
        string="Card Status",
    )
    mh_card_expiry_display = fields.Char(
        related="token_id.mh_card_expiry_display",
        string="Card Expires",
    )
