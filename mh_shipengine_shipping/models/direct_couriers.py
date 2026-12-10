"""Direct courier connections (Purolator, Canada Post, UPS, Loomis).

Every courier runs on its own connection: a Test / Production environment
and its own credentials, with a "Test Connection" button that proves they
work. The rating, label, void and manifest code lives in
models/<courier>_direct.py. The "Connect via" fields date from the ShipTime
days (ShipTime was retired in Nov 2026); they are kept, always "Direct", so
the couriers' "is it on Direct" checks keep working.
"""

import base64
import logging
import re
from xml.sax.saxutils import escape

import requests

from odoo import _, fields, models
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)

CONNECT_VIA = [("direct", "Direct")]
ENVIRONMENTS = [("test", "Test"), ("production", "Production")]

PUROLATOR_URLS = {
    "test": "https://devwebservices.purolator.com/EWS",
    "production": "https://webservices.purolator.com/EWS",
}
CANADA_POST_URLS = {
    "test": "https://ct.soa-gw.canadapost.ca",
    "production": "https://soa-gw.canadapost.ca",
}
UPS_URLS = {
    "test": "https://wwwcie.ups.com",
    "production": "https://onlinetools.ups.com",
}


def _notify(title, message, kind="success", sticky=False):
    return {
        "type": "ir.actions.client",
        "tag": "display_notification",
        "params": {"title": title, "message": message, "type": kind, "sticky": sticky},
    }


def _short(text, length=600):
    text = " ".join((text or "").split())
    return text if len(text) <= length else text[:length] + "..."


class ResCompanyDirectCouriers(models.Model):
    _inherit = "res.company"

    # ---- Purolator (E-Ship Web Services, SOAP v2) ----
    mh_puro_connect_via = fields.Selection(CONNECT_VIA, string="Purolator: Connect via", default="direct", required=True)
    mh_puro_environment = fields.Selection(ENVIRONMENTS, string="Purolator Environment", default="test", required=True)
    mh_puro_key = fields.Char(string="Purolator Key", copy=False, groups="base.group_system")
    mh_puro_password = fields.Char(string="Purolator Key Password", copy=False, groups="base.group_system")
    mh_puro_user_token = fields.Char(
        string="Purolator User Token", copy=False, groups="base.group_system",
        help="Activation key / user token from the Purolator developer program, if your key was issued with one.")
    mh_puro_account = fields.Char(string="Purolator Billing Account #", copy=False)

    # ---- Canada Post (Developer Portal app: key / secret, OAuth) ----
    mh_cp_connect_via = fields.Selection(CONNECT_VIA, string="Canada Post: Connect via", default="direct", required=True)
    mh_cp_environment = fields.Selection(ENVIRONMENTS, string="Canada Post Environment", default="test", required=True)
    mh_cp_username = fields.Char(string="Canada Post API Key", copy=False, groups="base.group_system")
    mh_cp_password = fields.Char(string="Canada Post API Secret", copy=False, groups="base.group_system")
    mh_cp_customer_number = fields.Char(
        string="Canada Post Customer #", copy=False,
        help="The 10-digit customer number on your Canada Post business account (e.g. 0001234567).")
    mh_cp_contract_id = fields.Char(
        string="Canada Post Contract #", copy=False,
        help="Your parcel contract / agreement number (10 digits) for commercial prices. Leave "
        "empty if you have no contract (e.g. Solutions for Small Business).")

    # ---- UPS (REST, OAuth client credentials) ----
    mh_ups_connect_via = fields.Selection(CONNECT_VIA, string="UPS: Connect via", default="direct", required=True)
    mh_ups_environment = fields.Selection(ENVIRONMENTS, string="UPS Environment", default="test", required=True)
    mh_ups_client_id = fields.Char(string="UPS Client ID", copy=False, groups="base.group_system")
    mh_ups_client_secret = fields.Char(string="UPS Client Secret", copy=False, groups="base.group_system")
    mh_ups_account = fields.Char(string="UPS Account #", copy=False)

    # ---- Loomis Express ----
    mh_loomis_connect_via = fields.Selection(CONNECT_VIA, string="Loomis: Connect via", default="direct", required=True)
    mh_loomis_environment = fields.Selection(ENVIRONMENTS, string="Loomis Environment", default="test", required=True)
    mh_loomis_user = fields.Char(string="Loomis User ID", copy=False, groups="base.group_system")
    mh_loomis_password = fields.Char(string="Loomis Password", copy=False, groups="base.group_system")
    mh_loomis_account = fields.Char(string="Loomis Shipper #", copy=False)

    # ------------------------------------------------------------------
    # Purolator
    # ------------------------------------------------------------------
    def _mh_puro_soap(self, service_path, action, body_xml, version="2.0", api="V2", ns="v2"):
        """POST one Purolator SOAP request; returns (status, text).

        Most services are E-Ship v2 (EWS/V2, datatypes/v2); Shipping Documents
        is still v1 (EWS/V1, datatypes/v1). The body uses the same prefix."""
        self.ensure_one()
        company = self.sudo()
        if not (company.mh_puro_key and company.mh_puro_password):
            raise UserError(_("Enter the Purolator Key and Key Password first."))
        envelope = (
            '<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/" '
            'xmlns:%(ns)s="http://purolator.com/pws/datatypes/%(ns)s">'
            "<soapenv:Header><%(ns)s:RequestContext>"
            "<%(ns)s:Version>%(version)s</%(ns)s:Version><%(ns)s:Language>en</%(ns)s:Language>"
            "<%(ns)s:GroupID>Odoo</%(ns)s:GroupID><%(ns)s:RequestReference>Odoo</%(ns)s:RequestReference>"
            "%(token)s"
            "</%(ns)s:RequestContext></soapenv:Header>"
            "<soapenv:Body>%(body)s</soapenv:Body></soapenv:Envelope>"
        ) % {
            "ns": ns,
            "version": version,
            "token": "<%s:UserToken>%s</%s:UserToken>" % (ns, escape(company.mh_puro_user_token), ns) if company.mh_puro_user_token else "",
            "body": body_xml,
        }
        url = "%s/%s/%s" % (PUROLATOR_URLS[company.mh_puro_environment], api, service_path)
        try:
            response = requests.post(
                url,
                data=envelope.encode("utf-8"),
                auth=(company.mh_puro_key, company.mh_puro_password),
                headers={
                    "Content-Type": "text/xml; charset=utf-8",
                    "SOAPAction": "http://purolator.com/pws/service/%s/%s" % (ns, action),
                },
                timeout=30,
            )
        except requests.RequestException as err:
            raise UserError(_("Could not reach Purolator (%(url)s): %(err)s") % {"url": url, "err": err})
        return response.status_code, response.text

    @staticmethod
    def _mh_puro_has_errors(text):
        """True on a SOAP fault or a non-empty <Errors> list (an empty one prints as <Errors />)."""
        if "Fault>" in text:
            return True
        return bool(re.search(r"<(?:\w+:)?Errors\s*>\s*<(?!/)", text))

    def action_mh_puro_test_connection(self):
        self.ensure_one()
        body = (
            "<v2:ValidateCityPostalCodeZipRequest><v2:Addresses><v2:ShortAddress>"
            "<v2:City>Toronto</v2:City><v2:Province>ON</v2:Province>"
            "<v2:Country>CA</v2:Country><v2:PostalCode>M5V3L9</v2:PostalCode>"
            "</v2:ShortAddress></v2:Addresses></v2:ValidateCityPostalCodeZipRequest>"
        )
        status, text = self._mh_puro_soap(
            "ServiceAvailability/ServiceAvailabilityService.asmx", "ValidateCityPostalCodeZip", body)
        if status == 200 and not self._mh_puro_has_errors(text):
            return _notify(_("Purolator Connected"), _("%(env)s credentials work.") % {
                "env": dict(ENVIRONMENTS)[self.mh_puro_environment]})
        if status == 401:
            raise UserError(_("Purolator refused the Key / Key Password (HTTP 401). Check they are for the %s environment.")
                            % dict(ENVIRONMENTS)[self.mh_puro_environment])
        raise UserError(_("Purolator answered HTTP %(status)s:\n%(text)s") % {"status": status, "text": _short(text)})

    # ------------------------------------------------------------------
    # Canada Post
    # ------------------------------------------------------------------
    def action_mh_cp_test_connection(self):
        self.ensure_one()
        company = self.sudo()
        if not (company.mh_cp_username and company.mh_cp_password):
            raise UserError(_("Enter the Canada Post API Username and Password first."))
        url = "%s/rs/ship/service?country=CA" % CANADA_POST_URLS[company.mh_cp_environment]
        try:
            response = requests.get(
                url,
                auth=(company.mh_cp_username, company.mh_cp_password),
                headers={"Accept": "application/vnd.cpc.ship.rate-v4+xml", "Accept-language": "en-CA"},
                timeout=30,
            )
        except requests.RequestException as err:
            raise UserError(_("Could not reach Canada Post: %s") % err)
        if response.status_code == 200:
            count = response.text.count("<service-code>")
            return _notify(_("Canada Post Connected"), _("%(env)s credentials work. %(n)s service(s) available.") % {
                "env": dict(ENVIRONMENTS)[company.mh_cp_environment], "n": count})
        if response.status_code == 401:
            raise UserError(_("Canada Post refused the API username / password (HTTP 401). "
                              "Test keys only work on Test, production keys only on Production."))
        raise UserError(_("Canada Post answered HTTP %(s)s:\n%(t)s") % {"s": response.status_code, "t": _short(response.text)})

    # ------------------------------------------------------------------
    # UPS
    # ------------------------------------------------------------------
    def _mh_ups_token(self):
        self.ensure_one()
        company = self.sudo()
        if not (company.mh_ups_client_id and company.mh_ups_client_secret):
            raise UserError(_("Enter the UPS Client ID and Client Secret first."))
        url = "%s/security/v1/oauth/token" % UPS_URLS[company.mh_ups_environment]
        basic = base64.b64encode(("%s:%s" % (company.mh_ups_client_id, company.mh_ups_client_secret)).encode()).decode()
        headers = {"Authorization": "Basic %s" % basic, "Content-Type": "application/x-www-form-urlencoded"}
        if company.mh_ups_account:
            headers["x-merchant-id"] = company.mh_ups_account
        try:
            response = requests.post(url, data={"grant_type": "client_credentials"}, headers=headers, timeout=30)
        except requests.RequestException as err:
            raise UserError(_("Could not reach UPS: %s") % err)
        if response.status_code != 200:
            raise UserError(_("UPS refused the credentials (HTTP %(s)s):\n%(t)s") % {
                "s": response.status_code, "t": _short(response.text)})
        return response.json().get("access_token")

    def action_mh_ups_test_connection(self):
        self.ensure_one()
        token = self._mh_ups_token()
        if not token:
            raise UserError(_("UPS answered without an access token."))
        return _notify(_("UPS Connected"), _("%s credentials work.") % dict(ENVIRONMENTS)[self.mh_ups_environment])

    # ------------------------------------------------------------------
    # Loomis
    # ------------------------------------------------------------------
    def action_mh_loomis_test_connection(self):
        """Rate one 5 lb box from the company to itself."""
        self.ensure_one()
        company = self.sudo()
        if not (company.mh_loomis_user and company.mh_loomis_password and company.mh_loomis_account):
            raise UserError(_("Enter the Loomis User ID, Password and Shipper # first."))
        unit = company.mh_shipengine_weight_unit or "pound"
        weight = {"pound": 5.0, "kilogram": 2.27, "ounce": 80.0, "gram": 2268.0}.get(unit, 5.0)
        package = {
            "weight": {"value": weight, "unit": unit},
            "dimensions": {"unit": "inch", "length": 12.0, "width": 8.0, "height": 6.0},
        }
        rate_request = company._mh_shiptime_rate_request(company.partner_id, company.partner_id, [package])
        quotes, messages = company._mh_loomis_direct_quotes(rate_request)
        if not quotes:
            raise UserError(_("Loomis returned no rate:\n%s") % _short("\n".join(str(m) for m in messages) or "-"))
        return _notify(_("Loomis Connected"), _("%(env)s credentials work. %(n)s service(s) quoted.") % {
            "env": dict(ENVIRONMENTS)[company.mh_loomis_environment], "n": len(quotes)})
