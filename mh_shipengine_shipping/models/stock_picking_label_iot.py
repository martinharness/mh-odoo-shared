"""ShipTime label as a printable report (IoT direct print).

ShipTime labels are carrier PDFs stored on the delivery, not QWeb reports, so
they could not be given IoT printers on the Reports list.  The "ShipTime Label
(4x6)" report (data/report_shiptime_label.xml) wraps the stored label: its
rendering is replaced in ir.actions.report._render_qweb_pdf by the label PDF
itself (several deliveries print as one merged PDF).

Once that report has IoT devices, the label goes straight to the label
printer: after buying a label in the ShipTime wizard and from the delivery's
Label PDF button.  With no IoT devices on the report, both keep downloading
the PDF exactly as before.  The report is also in the delivery's Print menu
for reprints.
"""

import base64

from odoo import _, models
from odoo.exceptions import UserError
from odoo.tools import pdf as pdf_tools

SHIPTIME_LABEL_REPORT = "mh_shipengine_shipping.report_shiptime_label"


class StockPicking(models.Model):
    _inherit = "stock.picking"

    def _mh_shiptime_label_iot_report(self):
        """The ShipTime Label report when it has IoT printers, else False."""
        report = self.env.ref(
            "mh_shipengine_shipping.action_report_shiptime_label", raise_if_not_found=False
        )
        if report and "device_ids" in report._fields and report.sudo().device_ids:
            return report
        return False

    def _mh_shiptime_label_pdf_bytes(self):
        """The delivery's label as PDF bytes (fetched / converted and cached
        the same way as the Label PDF button)."""
        self.ensure_one()
        if not self.mh_shipengine_label_id:
            raise UserError(_("Delivery %s has no active shipping label.") % self.display_name)

        attachment = self.mh_shipengine_label_pdf_attachment_id
        if not attachment:
            attachment = self.mh_shipengine_label_attachment_id
            if not attachment and str(self.mh_shipengine_shipment_id or "").isdigit():
                attachment = self._mh_shipengine_fetch_label_attachment(self.mh_shipengine_label_url)
                if attachment:
                    self.mh_shipengine_label_attachment_id = attachment.id
            if attachment and not (
                attachment.mimetype == "application/pdf"
                or (attachment.name or "").lower().endswith(".pdf")
            ):
                attachment = False
        if attachment and attachment.datas:
            return base64.b64decode(attachment.datas)

        # Older ZPL label: let the Label PDF button convert and cache it.
        self.with_context(mh_shiptime_label_download=True).action_mh_shipengine_label_pdf()
        attachment = self.mh_shipengine_label_pdf_attachment_id
        if attachment and attachment.datas:
            return base64.b64decode(attachment.datas)
        raise UserError(_("Could not read the shipping label of %s.") % self.display_name)

    def action_mh_shipengine_label_pdf(self):
        """Label PDF button: print to the IoT label printer when the ShipTime
        Label report has one, otherwise download as before."""
        if not self.env.context.get("mh_shiptime_label_download"):
            report = self._mh_shiptime_label_iot_report()
            if report:
                self.ensure_one()
                if not self.mh_shipengine_label_id:
                    raise UserError(_("No active shipping label exists on this delivery."))
                return report.report_action(self)
        return super().action_mh_shipengine_label_pdf()


class IrActionsReport(models.Model):
    _inherit = "ir.actions.report"

    def _render_qweb_pdf(self, report_ref, res_ids=None, data=None):
        report = self._get_report(report_ref)
        if report.report_name == SHIPTIME_LABEL_REPORT:
            pickings = self.env["stock.picking"].browse(res_ids or [])
            streams = [picking._mh_shiptime_label_pdf_bytes() for picking in pickings]
            if not streams:
                raise UserError(_("Select a delivery with a shipping label to print."))
            content = streams[0] if len(streams) == 1 else pdf_tools.merge_pdf(streams)
            return content, "pdf"
        return super()._render_qweb_pdf(report_ref, res_ids=res_ids, data=data)
