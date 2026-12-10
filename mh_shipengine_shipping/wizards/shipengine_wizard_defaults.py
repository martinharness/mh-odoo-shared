from odoo import fields, models


class MhShipEngineWizardPackage(models.TransientModel):
    _inherit = "mh.shipengine.wizard.package"

    # A package added by hand in the rate-shop wizard used to start at zero in
    # every dimension. Default new packages to 5 in each dimension - like the
    # first package - so the user only has to adjust what differs (Jake's ask).
    length = fields.Float(required=True, default=5.0)
    width = fields.Float(required=True, default=5.0)
    height = fields.Float(required=True, default=5.0)


class MhShipEngineWizard(models.TransientModel):
    _inherit = "mh.shipengine.wizard"

    def action_back_to_order(self):
        # Persist the package dimensions when leaving the wizard, so edits are
        # not lost if the user backs out without applying a rate or printing a
        # label. Skipped while a label is active (packages are locked then).
        if self.package_line_ids and not self.has_active_label:
            self._save_packages_to_order()
        return super().action_back_to_order()
