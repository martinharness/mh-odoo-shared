"""Label PDF button.

ShipTime labels are stored as PDFs, so the button simply serves the stored
label. Labels bought earlier as ZPL (through ShipEngine) are still around on
older deliveries; for those the stored ZPL is rendered to PDF with Labelary -
a public ZPL rendering service - and cached. Those labels are 4x6 at 203 dpi.

Kept in its own file as a thin extension of stock.picking so the large base
model file is untouched.
"""

import base64
import io
import logging

import requests

from odoo import _, fields, models
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)

# Old ZPL labels are 4x6 at 203 dpi (8 dots/mm). Omitting the label index
# returns a multi-page PDF with every label in the ZPL (multi-parcel).
_LABELARY_URL = "https://api.labelary.com/v1/printers/8dpmm/labels/4x6/"


class StockPicking(models.Model):
    _inherit = "stock.picking"

    mh_shipengine_label_pdf_attachment_id = fields.Many2one(
        "ir.attachment",
        string="Label PDF (converted)",
        copy=False,
        help="A PDF rendition of an older ZPL label, produced on demand by the "
        "Label PDF button and cached here.",
    )

    def _mh_shipengine_download_attachment(self, attachment):
        return {
            "type": "ir.actions.act_url",
            "url": "/web/content/%s?download=true" % attachment.id,
            "target": "self",
        }

    def _mh_shipengine_label_zpl_bytes(self):
        """The label's raw ZPL bytes - from the stored label attachment, or, if
        that is missing, re-downloaded from the stored label URL."""
        self.ensure_one()
        attachment = self.mh_shipengine_label_attachment_id
        if attachment and attachment.datas:
            return base64.b64decode(attachment.datas)
        if self.mh_shipengine_label_url:
            try:
                response = requests.get(self.mh_shipengine_label_url, timeout=60)
                if response.status_code == 200 and response.content:
                    return response.content
            except Exception:  # noqa: BLE001
                return b""
        return b""

    def _mh_shipengine_rotate_pdf_180(self, pdf_bytes):
        """Rotate every page of a PDF 180 degrees.

        Some carriers' ZPL (e.g. Loomis) starts with ^POI - Print Orientation
        Invert - so the label feeds out of the Zebra the right way up. Labelary
        honours ^POI faithfully, which makes the rendered PDF page upside down
        when opened in a viewer or printed to a plain sheet. For a reprint PDF
        we want it upright, so we flip the rendered page back 180 degrees.
        """
        try:
            from pypdf import PdfReader, PdfWriter
        except ImportError:  # pragma: no cover - older stacks
            try:
                from PyPDF2 import PdfReader, PdfWriter
            except ImportError:
                _logger.warning("No pypdf/PyPDF2 available; serving label PDF without rotation.")
                return pdf_bytes
        try:
            reader = PdfReader(io.BytesIO(pdf_bytes))
            writer = PdfWriter()
            for page in reader.pages:
                page.rotate(180)
                writer.add_page(page)
            out = io.BytesIO()
            writer.write(out)
            return out.getvalue()
        except Exception:  # noqa: BLE001
            _logger.exception("Could not rotate label PDF; serving as rendered.")
            return pdf_bytes

    def _mh_shipengine_zpl_to_pdf(self, zpl_bytes):
        """Render 4x6 / 203 dpi ZPL to a PDF via the Labelary API."""
        self.ensure_one()
        try:
            response = requests.post(
                _LABELARY_URL,
                headers={"Accept": "application/pdf"},
                files={"file": ("label.zpl", zpl_bytes)},
                timeout=45,
            )
        except Exception as exc:  # noqa: BLE001
            raise UserError(_("Could not reach the ZPL-to-PDF service:\n%s") % exc)
        if response.status_code != 200 or not response.content:
            raise UserError(_("ZPL-to-PDF conversion failed (HTTP %(code)s):\n%(body)s") % {
                "code": response.status_code,
                "body": (response.text or "")[:400],
            })
        pdf_bytes = response.content
        # A ^POI (print-orientation-invert) label renders upside down; flip it
        # back so the reprint PDF reads and prints the right way up.
        if b"^POI" in (zpl_bytes or b"").upper():
            pdf_bytes = self._mh_shipengine_rotate_pdf_180(pdf_bytes)
        return pdf_bytes

    def action_mh_shipengine_label_pdf(self):
        """Download the label as a PDF.

        A stored PDF label (every ShipTime label) is served as-is. An older ZPL
        label is rendered to PDF via Labelary and cached so a repeat click does
        not convert again.
        """
        self.ensure_one()
        if not self.mh_shipengine_label_id:
            raise UserError(_("No active shipping label exists on this delivery."))

        if self.mh_shipengine_label_pdf_attachment_id:
            return self._mh_shipengine_download_attachment(self.mh_shipengine_label_pdf_attachment_id)

        attachment = self.mh_shipengine_label_attachment_id
        if not attachment and str(self.mh_shipengine_shipment_id or "").isdigit():
            # ShipTime label whose PDF was not stored at purchase: fetch it now.
            attachment = self._mh_shipengine_fetch_label_attachment(self.mh_shipengine_label_url)
            if attachment:
                self.mh_shipengine_label_attachment_id = attachment.id

        if attachment and (
            attachment.mimetype == "application/pdf"
            or (attachment.name or "").lower().endswith(".pdf")
        ):
            return self._mh_shipengine_download_attachment(attachment)

        zpl_bytes = self._mh_shipengine_label_zpl_bytes()
        if not zpl_bytes:
            raise UserError(_("Could not read the label to convert it to PDF."))
        if zpl_bytes[:4] == b"%PDF":
            pdf_bytes = zpl_bytes
        else:
            pdf_bytes = self._mh_shipengine_zpl_to_pdf(zpl_bytes)
        pdf_attachment = self.env["ir.attachment"].create({
            "name": "Shipping Label - %s.pdf" % (self.name or "label"),
            "type": "binary",
            "datas": base64.b64encode(pdf_bytes),
            "res_model": "stock.picking",
            "res_id": self.id,
            "mimetype": "application/pdf",
        })
        self.mh_shipengine_label_pdf_attachment_id = pdf_attachment.id
        return self._mh_shipengine_download_attachment(pdf_attachment)

    def action_mh_shipengine_void_label(self):
        """Also drop the cached converted PDF when the label is voided."""
        pdf_attachment = self.mh_shipengine_label_pdf_attachment_id
        result = super().action_mh_shipengine_void_label()
        if pdf_attachment:
            pdf_attachment.unlink()
        if self.mh_shipengine_label_pdf_attachment_id:
            self.mh_shipengine_label_pdf_attachment_id = False
        return result
