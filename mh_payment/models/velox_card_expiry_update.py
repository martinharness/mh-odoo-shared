"""Update the expiry date of a saved Velox card without re-entering the card.

When a customer's bank re-issues the same card number with a new expiry, the
Customer Vault record only needs its ``ccexp`` changed. Velox (an NMI gateway)
does that with ``customer_vault=update_customer``: only the fields sent are
changed, so the card number never has to pass through Odoo.

Entry point: the "Update Expiry" button beside "Remove Velox Card" on a saved
card, which opens ``mh.velox.card.expiry.wizard``.
"""

from odoo import _, models
from odoo.exceptions import UserError


class PaymentProviderVeloxExpiry(models.Model):
    _inherit = "payment.provider"

    def _velox_update_vault_expiry(self, token, month, year):
        """Send the new expiry (MMYY) for ``token``'s Customer Vault record."""
        self.ensure_one()
        token.ensure_one()
        vault_id = token.provider_ref or token.velox_customer_vault_id
        if not vault_id:
            raise UserError(_("This card has no Velox Customer Vault ID, so it can't be updated."))
        payload = {
            "customer_vault": "update_customer",
            "customer_vault_id": vault_id,
            "ccexp": "%02d%02d" % (int(month), int(year) % 100),
        }
        # A UserError here (neutralized copy, gateway unreachable) stops the
        # wizard before anything changes in Odoo.
        response = self._velox_request(
            payload,
            operation_label="customer_vault_update_expiry",
            include_test_mode=False,
        )
        if not self._velox_is_approved(response):
            raise UserError(_(
                "Velox did not accept the new expiry date: %s",
                self._velox_get_error_message(response),
            ))
        return response


class PaymentTokenVeloxExpiry(models.Model):
    _inherit = "payment.token"

    def action_mh_velox_update_expiry(self):
        self.ensure_one()
        if self.provider_code != "velox":
            raise UserError(_("Only Velox cards can be updated here."))
        return {
            "name": _("Update Card Expiry"),
            "type": "ir.actions.act_window",
            "res_model": "mh.velox.card.expiry.wizard",
            "view_mode": "form",
            "target": "new",
            "context": {"default_token_id": self.id},
        }
