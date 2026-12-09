import json
import logging
from datetime import datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from urllib.parse import urljoin
from zoneinfo import ZoneInfo

import requests

from odoo import _, api, fields, models
from odoo.exceptions import AccessDenied, UserError, ValidationError

_logger = logging.getLogger(__name__)


class PosPaymentMethod(models.Model):
    _inherit = "pos.payment.method"

    def _get_payment_terminal_selection(self):
        return super()._get_payment_terminal_selection() + [("payfacto", "PayFacto / 360 Payments")]

    # Legacy fields kept intentionally so existing databases upgrade cleanly and old
    # values are not lost. They are no longer used by the 360 Payments API flow.
    payfacto_tpv_client = fields.Char(
        string="Legacy TPV Client",
        help="Deprecated PayFacto cloud TPV client identifier. The 360 Payments API uses Terminal ID instead.",
        copy=False,
    )
    payfacto_terminal_serial = fields.Char(string="Terminal Serial", copy=False)
    payfacto_connection_address = fields.Char(
        string="Legacy Connection Address",
        default="terminal.payfacto.cloud",
        copy=False,
    )
    payfacto_connection_port = fields.Integer(string="Legacy Connection Port", default=7070)
    payfacto_sale_path = fields.Char(
        string="Legacy Sale API Path",
        default="/",
        groups="base.group_erp_manager",
    )
    payfacto_cancel_path = fields.Char(
        string="Legacy Cancel API Path",
        default="/",
        groups="base.group_erp_manager",
    )

    payfacto_api_base_url = fields.Char(
        string="360 API Base URL",
        default="https://velox360.com/services/api.asmx/",
        help="Base URL for the 360 Payments / eConduit API.",
        copy=False,
        groups="base.group_erp_manager",
    )
    payfacto_api_key = fields.Char(
        string="360 API Key",
        copy=False,
        groups="base.group_erp_manager",
    )
    payfacto_api_password = fields.Char(
        string="360 API Password",
        copy=False,
        groups="base.group_erp_manager",
    )
    payfacto_terminal_id = fields.Char(
        string="360 Terminal ID",
        copy=False,
        help="TerminalID returned by the 360 Payments pairTerminal call.",
    )
    payfacto_merchant_id = fields.Char(
        string="360 Merchant ID",
        copy=False,
        help="Optional. Used only for multi-MID terminal applications.",
        groups="base.group_erp_manager",
    )
    payfacto_timeout = fields.Integer(
        string="Timeout Seconds",
        default=180,
        help="Maximum wait for a runTransaction call. 360 Payments can hold the request while the customer uses the terminal.",
    )
    payfacto_latest_response = fields.Text(copy=False, groups="base.group_erp_manager")

    @api.model
    def _load_pos_data_fields(self, config):
        fields_to_load = super()._load_pos_data_fields(config)
        fields_to_load += [
            "payfacto_terminal_id",
            "payfacto_timeout",
        ]
        return fields_to_load

    @api.constrains("payfacto_terminal_id", "use_payment_terminal")
    def _check_payfacto_terminal_id_unique(self):
        for payment_method in self:
            if payment_method.use_payment_terminal != "payfacto" or not payment_method.payfacto_terminal_id:
                continue
            existing = self.sudo().search([
                ("id", "!=", payment_method.id),
                ("use_payment_terminal", "=", "payfacto"),
                ("payfacto_terminal_id", "=", payment_method.payfacto_terminal_id),
            ], limit=1)
            if existing:
                raise ValidationError(_(
                    "360 Terminal ID %(terminal)s is already used on payment method %(method)s.",
                    terminal=payment_method.payfacto_terminal_id,
                    method=existing.display_name,
                ))

    def _is_write_forbidden(self, fields):
        fields = set(fields or [])
        return super()._is_write_forbidden(fields - {"payfacto_latest_response"})

    def _check_payfacto_access(self):
        if not self.env.su and not self.env.user.has_group("point_of_sale.group_pos_user"):
            raise AccessDenied()

    def _payfacto_base_url(self):
        self.ensure_one()
        url = (self.sudo().payfacto_api_base_url or "").strip()
        if not url:
            url = "https://velox360.com/services/api.asmx/"
        if not url.startswith(("http://", "https://")):
            url = "https://" + url
        return url.rstrip("/") + "/"

    def _payfacto_common_params(self):
        self.ensure_one()
        missing = []
        if not self.sudo().payfacto_api_key:
            missing.append(_("360 API Key"))
        if not self.sudo().payfacto_api_password:
            missing.append(_("360 API Password"))
        if not self.sudo().payfacto_terminal_id:
            missing.append(_("360 Terminal ID"))
        if missing:
            raise UserError(_(
                "Missing PayFacto / 360 Payments credentials on payment method %(method)s: %(fields)s",
                method=self.display_name,
                fields=", ".join(missing),
            ))
        return {
            "key": self.sudo().payfacto_api_key,
            "password": self.sudo().payfacto_api_password,
            "terminalId": self.sudo().payfacto_terminal_id,
        }

    def _payfacto_call(self, endpoint, params):
        self.ensure_one()
        self._check_payfacto_access()
        url = urljoin(self._payfacto_base_url(), endpoint.lstrip("/"))
        timeout = max(self.sudo().payfacto_timeout or 180, 30)
        clean_params = {key: "" if value is None else value for key, value in (params or {}).items()}
        _logger.info(
            "Sending PayFacto / 360 Payments request to %s for terminal %s",
            url,
            self.sudo().payfacto_terminal_id,
        )
        try:
            response = requests.get(url, params=clean_params, headers={"Accept": "application/json"}, timeout=timeout)
        except requests.RequestException as error:
            raise UserError(_("Could not reach PayFacto / 360 Payments terminal service: %s", error)) from error

        try:
            data = response.json()
        except ValueError:
            data = {"raw": response.text}

        if isinstance(data, str):
            try:
                data = json.loads(data)
            except ValueError:
                data = {"raw": data}
        if not isinstance(data, dict):
            data = {"raw": data}

        if response.status_code >= 400:
            message = data.get("Message") or data.get("ErrorMessage") or data.get("raw") or response.text
            raise UserError(_(
                "PayFacto / 360 Payments request failed (%(status)s): %(message)s",
                status=response.status_code,
                message=message,
            ))

        if str(data.get("Status") or "").lower() == "error":
            raise UserError(data.get("ErrorMessage") or _("PayFacto / 360 Payments returned an error."))

        self.sudo().payfacto_latest_response = json.dumps(data)
        return data

    def _format_amount(self, amount):
        try:
            value = Decimal(str(amount or "0"))
        except (InvalidOperation, ValueError) as error:
            raise UserError(_("Invalid PayFacto / 360 Payments amount: %s", amount)) from error
        if value <= 0:
            raise UserError(_("PayFacto / 360 Payments can only process positive payment amounts."))
        return str(value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))

    def _reference(self, payload):
        reference = (payload or {}).get("reference") or (payload or {}).get("refID")
        if not reference:
            raise UserError(_("Missing PayFacto / 360 Payments reference ID."))
        return str(reference)[:64]

    def _central_date(self, payload):
        requested_at = (payload or {}).get("requested_at")
        if requested_at:
            try:
                return datetime.fromisoformat(requested_at.replace("Z", "+00:00")).astimezone(
                    ZoneInfo("America/Chicago")
                ).strftime("%m%d%Y")
            except Exception:
                _logger.info("Could not parse PayFacto requested_at value %s", requested_at)
        return datetime.now(ZoneInfo("America/Chicago")).strftime("%m%d%Y")

    def _run_transaction_params(self, command, payload, include_amount=True):
        params = self._payfacto_common_params()
        params.update({
            "command": command,
            "refID": self._reference(payload),
            "invoiceNumber": (payload or {}).get("invoice_number") or "",
            "merchantId": self.sudo().payfacto_merchant_id or "",
            "token": (payload or {}).get("token") or "",
            "expDate": (payload or {}).get("expDate") or (payload or {}).get("exp_date") or "",
        })
        if include_amount:
            params["amount"] = self._format_amount((payload or {}).get("amount"))
        return params

    def proxy_payfacto_sale(self, payment_payload):
        self.ensure_one()
        if not payment_payload:
            raise UserError(_("Invalid PayFacto / 360 Payments payment request."))
        return self._payfacto_call("runTransaction2", self._run_transaction_params("Sale", payment_payload))

    def proxy_payfacto_refund(self, refund_payload):
        self.ensure_one()
        if not refund_payload:
            raise UserError(_("Invalid PayFacto / 360 Payments refund request."))
        return self._payfacto_call("runTransaction2", self._run_transaction_params("Refund", refund_payload))

    def proxy_payfacto_cancel(self, cancel_payload):
        self.ensure_one()
        if not cancel_payload:
            raise UserError(_("Invalid PayFacto / 360 Payments cancel request."))
        # 360 Payments documents cancellation at the terminal, and Void as the API
        # command for a transaction-level follow-up. This attempts a Void against
        # the original RefID when Odoo removes a pending electronic payment line.
        return self._payfacto_call("runTransaction2", self._run_transaction_params("Void", cancel_payload))

    def proxy_payfacto_check_status(self, status_payload):
        self.ensure_one()
        if not status_payload:
            raise UserError(_("Invalid PayFacto / 360 Payments status request."))
        params = self._payfacto_common_params()
        params.update({
            "command": status_payload.get("command") or "Sale",
            "refID": self._reference(status_payload),
            "date": status_payload.get("date") or self._central_date(status_payload),
        })
        if self.sudo().payfacto_merchant_id:
            params["merchantID"] = self.sudo().payfacto_merchant_id
            return self._payfacto_call("checkStatus2", params)
        return self._payfacto_call("checkStatus", params)

    def get_latest_payfacto_status(self):
        self.ensure_one()
        self._check_payfacto_access()
        latest_response = self.sudo().payfacto_latest_response
        return json.loads(latest_response) if latest_response else False
