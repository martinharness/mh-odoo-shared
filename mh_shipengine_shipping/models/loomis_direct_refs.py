"""Loomis direct: references and dimensions as Loomis certification expects.

* Each box carries its own package reference: the delivery number, with
  "-1", "-2", ... added when the shipment has several boxes.
* The delivery number also goes in the shipment's Cost Centre (the order
  number stays in Reference).
* A box with no dimensions (any of length / width / height left at 0) is
  sent without dimensions, instead of being rounded up to 1 x 1 x 1 in.
"""

from odoo import models

from .loomis_direct import _clip


class ResCompanyLoomisRefs(models.Model):
    _inherit = "res.company"

    def _mh_loomis_packages(self, rate_request, ref2=""):
        items = rate_request.get("lineItems") or [{"weight": 1.0}]
        xml = []
        for index, item in enumerate(items, start=1):
            weight = min(max(round(float(item.get("weight") or 0.0), 1), 0.1), 999.9)
            raw = [float(item.get(k) or 0.0) for k in ("length", "width", "height")]
            parts = []
            if all(d > 0 for d in raw):
                dims = sorted((min(max(round(d, 1), 1.0), 999.9) for d in raw), reverse=True)
                parts += [
                    self._mh_loomis_pair("package_info_num", "HEIGHT", dims[2]),
                    self._mh_loomis_pair("package_info_num", "LENGTH", dims[0]),
                    self._mh_loomis_pair("package_info_num", "WIDTH", dims[1]),
                ]
            if ref2:
                ref = ref2 if len(items) == 1 else "%s-%s" % (ref2, index)
                parts.append(self._mh_loomis_pair("package_info_str", "REFERENCE", _clip(ref, 40)))
            parts.append("<xsd1:reported_weight>%s</xsd1:reported_weight>" % weight)
            xml.append("<xsd1:packages>%s</xsd1:packages>" % "".join(parts))
        return "".join(xml)

    def _mh_loomis_shipment_xml(self, rate_request, service_type, day, ref1="", ref2="", collect=""):
        xml = super()._mh_loomis_shipment_xml(
            rate_request, service_type, day, ref1=ref1, ref2=ref2, collect=collect)
        if ref2:
            pair = self._mh_loomis_pair("shipment_info_str", "COST_CENTRE", _clip(ref2, 40))
            marker = "<xsd1:shipment_info_str>"
            at = xml.find(marker)
            xml = xml[:at] + pair + xml[at:] if at >= 0 else xml + pair
        return xml
