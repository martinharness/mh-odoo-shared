"""Wizard hook for the Label PDF button.

Thin _inherit extension so the large base wizard file is untouched: the button
in the wizard's Label Status box calls this, which delegates to the delivery.
"""

from odoo import _, models
from odoo.exceptions import UserError


class MhShipEngineWizard(models.TransientModel):
    _inherit = "mh.shipengine.wizard"

    def action_open_label_pdf(self):
        self.ensure_one()
        if not self.picking_id:
            raise UserError(_("Open the delivery order to manage its label."))
        return self.picking_id.action_mh_shipengine_label_pdf()
