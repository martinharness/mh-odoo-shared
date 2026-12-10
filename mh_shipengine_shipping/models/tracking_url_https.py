"""Keep every saved carrier tracking link on HTTPS.

ShipTime hands back the carrier's tracking link with each label
(``carrierTrackingUrl``). Since 2026-10-16 it has been returning Loomis's
retired address, ``http://www.loomisexpress.com/ca/wfTrackingStatus.aspx
?PieceNumber=...``, which only works through a redirect and goes out to
customers as a plain-HTTP link in the invoice email. UPS links have also come
back as HTTP.

Rather than trust whatever ShipTime sends, the link is normalised wherever it
is stored - on the delivery and on each tracking-number row - so the invoice
email, the Track buttons and the portal all read the same clean link:

* an old Loomis link becomes the current Loomis tracking page for the same
  piece number;
* ``http://`` becomes ``https://``, a scheme-less link gets ``https://``.
"""

import re

from odoo import api, models

_OLD_LOOMIS = re.compile(
    r"loomisexpress\.com/.*?[?&]PieceNumber=([A-Za-z0-9]+)", re.IGNORECASE
)
LOOMIS_TRACK_URL = "https://www.loomis-express.com/loomship/Track/TrackResults?s=%s"


def mh_https_tracking_url(url):
    """Return ``url`` as an HTTPS link (see the module docstring)."""
    if not url or not isinstance(url, str):
        return url
    url = url.strip()
    if not url:
        return url
    match = _OLD_LOOMIS.search(url)
    if match:
        return LOOMIS_TRACK_URL % match.group(1)
    lower = url.lower()
    if lower.startswith("https://"):
        return url
    if lower.startswith("http://"):
        return "https://" + url[7:]
    if url.startswith("//"):
        return "https:" + url
    if "://" in url:
        # Some other scheme - not ours to rewrite.
        return url
    return "https://" + url


def _normalise_vals(vals, field_name):
    if vals.get(field_name):
        vals[field_name] = mh_https_tracking_url(vals[field_name])
    return vals


class StockPicking(models.Model):
    _inherit = "stock.picking"

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            _normalise_vals(vals, "mh_shipengine_tracking_url")
        return super().create(vals_list)

    def write(self, vals):
        _normalise_vals(vals, "mh_shipengine_tracking_url")
        return super().write(vals)


class MhShipengineTracking(models.Model):
    _inherit = "mh.shipengine.tracking"

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            _normalise_vals(vals, "tracking_url")
        return super().create(vals_list)

    def write(self, vals):
        _normalise_vals(vals, "tracking_url")
        return super().write(vals)
