"""After buying a label, print it to the IoT label printer.

Thin _inherit extension: when the ShipTime Label report has IoT printers, the
post-purchase client action prints the label through that report instead of
downloading the PDF, then lands back on the delivery as before.
"""

from odoo import models


class MhShipEngineWizard(models.TransientModel):
    _inherit = "mh.shipengine.wizard"

    def _print_label_from_rate(self, rate, apply_to_order=False):
        action = super()._print_label_from_rate(rate, apply_to_order=apply_to_order)
        picking = self.picking_id
        report = picking._mh_shiptime_label_iot_report() if picking else False
        if (
            report
            and isinstance(action, dict)
            and action.get("tag") == "mh_shipengine_download_and_return"
        ):
            params = action.setdefault("params", {})
            params.pop("download_url", None)
            params.pop("download_new_window", None)
            params["report_action"] = report.report_action(picking)
        return action
