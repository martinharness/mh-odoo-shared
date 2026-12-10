"""ShipTime wizard: the customer's "we choose" flag and the 10 cm default box.

Imported last, so these sit on top of every other override of the wizard.
"""

from odoo import fields, models

# Default package: a 10 cm cube (about 4 in on an inch database). Most
# parcels are small; the box is changed when it is not.
_DEFAULT_BOX = {
    "centimeter": (10.0, 10.0, 10.0),
    "inch": (4.0, 4.0, 4.0),
}


class MhShipEngineWizardPackage(models.TransientModel):
    _inherit = "mh.shipengine.wizard.package"

    # A package added by hand in the wizard starts as the same 10 cm cube.
    length = fields.Float(required=True, default=10.0)
    width = fields.Float(required=True, default=10.0)
    height = fields.Float(required=True, default=10.0)


class MhShipEngineWizard(models.TransientModel):
    _inherit = "mh.shipengine.wizard"

    def _mh_shiptime_default_box(self, company=None):
        company = company or self.company_id or self.env.company
        unit = company.mh_shipengine_dimension_unit or "inch"
        return _DEFAULT_BOX.get(unit, _DEFAULT_BOX["inch"])

    def _mh_shipengine_current_shipping_is_our_choice(self):
        # The order remembers that the customer left the service to us, so this
        # still holds after a rate has renamed the line to the courier service.
        self.ensure_one()
        if self.sale_order_id and self.sale_order_id.mh_shipping_our_choice:
            return True
        return super()._mh_shipengine_current_shipping_is_our_choice()
