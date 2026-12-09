"""Make backend PayFacto / 360 terminal charges idempotent across retries.

A terminal Sale is a single synchronous request that 360 Payments holds open
while the customer taps/inserts their card - up to the method's timeout
(default 180s). That is longer than the Odoo worker / proxy hard limit, so a
genuinely slow tap can have its worker killed mid-request. The web client then
re-sends the same RPC, and because the base wizard mints a fresh random
reference on every call, the retry fires a SECOND Sale. The terminal, still
finishing the first tap, answers "Transaction already in progress for requested
terminal", and the first (approved) charge is rolled back together with the
killed worker - so the customer is charged but Odoo shows the invoice unpaid.
This has happened on a live counter sale.

This layer removes the double-send regardless of what triggers it (worker kill
plus client retry, a double click, two charge wizards at once, an impatient
re-open of the wizard):

* A per-terminal Postgres advisory lock means only ONE terminal transaction can
  leave Odoo for a given terminal at a time, so two genuinely concurrent
  requests can never both send a Sale or race on the pinned reference.
* ``_transaction_payload`` pins a STABLE reference (and its timestamp) on the
  sale order / invoice and COMMITS it before the Sale leaves Odoo, so it
  survives a killed worker and a retried request reuses it instead of minting a
  new one.
* ``_charge_terminal`` / ``_refund_terminal`` never send a second transaction
  while a pinned reference is unresolved: they recover the result with a status
  check (checkStatus) instead. A "transaction already in progress" answer is
  likewise recovered, not reported as a failure.
* A fresh Sale is only ever re-sent over a pinned reference when the processor
  POSITIVELY and explicitly declined it (no capture). Anything ambiguous - an
  empty body, a "not found", a missing result, a transient error - keeps the
  reference and raises a "verify the batch" error for a human. The code never
  assumes "no charge" from the absence of a confirmation.
* The pinned reference is cleared the moment the charge is recorded (via the
  account.move / sale.order write hook, or - for the deposit path - on a clean
  action return) or the terminal returns an explicit final decline, so a later
  legitimate charge on the same record starts clean.

The safe direction is always preferred: when the result cannot be confirmed the
wizard raises a "verify on the terminal / batch" error and KEEPS the reference,
so the next attempt recovers it. It never silently records a charge that did
not happen, and never fires a charge that might duplicate one.

Imported last in ``wizards/__init__.py`` so this layer sits at the top of the
method-resolution order and ``super()`` still reaches every other wizard layer
(the payment-routing layer's response stash in particular).
"""

import json
import logging
import time

from odoo import _, models
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)

# How long a recovery status-check may poll before giving up and asking a human
# to verify. Kept well under the worker/proxy hard limit so the recovery request
# is never itself killed the way the original charge was.
_RECOVERY_DEADLINE_SECONDS = 60

# Fixed classid for the per-terminal pg_advisory_lock (paired with the terminal
# payment-method id). Any stable constant works; it only has to be the same for
# every worker of this database.
_TERMINAL_LOCK_CLASSID = 1833701446

# Phrases a 360 "transaction already in progress" response carries. Matched
# case-insensitively against the response's message/status fields.
_BUSY_PHRASES = (
    "already in progress",
    "in progress for requested terminal",
    "transaction in progress",
    "transaction already",
)

# Phrases that POSITIVELY indicate the processor saw the transaction and
# declined it (so there is no capture and a fresh send is safe). Deliberately
# conservative: anything NOT matched here is treated as "unknown", never as
# "safe to resend". "not found", empty bodies and generic errors do not match.
_DECLINE_PHRASES = (
    "declin",          # declined / decline
    "denied",
    "not approved",
    "do not honor",
    "do not honour",
    "insufficient",
    "nsf",
    "pick up card",
    "pickup card",
    "card expired",
    "expired card",
    "invalid card",
)


class PayFactoChargeWizardIdempotent(models.TransientModel):
    _inherit = "mh.payfacto.charge.wizard"

    # ------------------------------------------------------------------
    # Pinned-reference storage. Pinned on the sale order and/or invoice,
    # which survive a killed worker; the transient wizard does not.
    # ------------------------------------------------------------------
    def _charge_ref_targets(self):
        self.ensure_one()
        targets = []
        if self.invoice_id:
            targets.append(self.invoice_id.sudo())
        if self.sale_order_id:
            targets.append(self.sale_order_id.sudo())
        return targets

    def _existing_charge_ref(self):
        self.ensure_one()
        for record in self._charge_ref_targets():
            if record.mh_payfacto_pending_ref:
                return record.mh_payfacto_pending_ref
        return False

    def _existing_charge_ref_at(self):
        self.ensure_one()
        for record in self._charge_ref_targets():
            if record.mh_payfacto_pending_ref:
                return record.mh_payfacto_pending_ref_at or None
        return None

    def _set_charge_ref(self, ref, requested_at=None):
        self.ensure_one()
        for record in self._charge_ref_targets():
            record.write({
                "mh_payfacto_pending_ref": ref,
                "mh_payfacto_pending_ref_at": requested_at or False,
            })

    def _clear_charge_ref(self):
        self.ensure_one()
        for record in self._charge_ref_targets():
            if record.mh_payfacto_pending_ref or record.mh_payfacto_pending_ref_at:
                record.write({
                    "mh_payfacto_pending_ref": False,
                    "mh_payfacto_pending_ref_at": False,
                })

    # ------------------------------------------------------------------
    # Per-terminal advisory lock: only one terminal transaction may leave
    # Odoo per terminal at a time. Session-level so it survives the commit
    # in _transaction_payload, and is auto-released by Postgres if the
    # worker is killed.
    # ------------------------------------------------------------------
    def _mh_terminal_lock_key(self):
        return self.payment_method_id.id or 0

    def _mh_acquire_terminal_lock(self):
        key = self._mh_terminal_lock_key()
        if not key:
            return False
        self.env.cr.execute(
            "SELECT pg_try_advisory_lock(%s, %s)", (_TERMINAL_LOCK_CLASSID, key)
        )
        return bool(self.env.cr.fetchone()[0])

    def _mh_release_terminal_lock(self):
        key = self._mh_terminal_lock_key()
        if not key:
            return
        try:
            self.env.cr.execute(
                "SELECT pg_advisory_unlock(%s, %s)", (_TERMINAL_LOCK_CLASSID, key)
            )
            self.env.cr.fetchone()
        except Exception:
            _logger.exception(
                "PayFacto / 360: failed to release terminal advisory lock for method %s",
                key,
            )

    # ------------------------------------------------------------------
    # Stable, committed reference
    # ------------------------------------------------------------------
    def _transaction_payload(self, command):
        payload = super()._transaction_payload(command)
        existing = self._existing_charge_ref()
        if existing:
            # Reuse the reference a prior (possibly killed) attempt already sent,
            # so the terminal/processor sees one logical transaction.
            payload["reference"] = existing
            payload["payment_uuid"] = existing
            existing_at = self._existing_charge_ref_at()
            if existing_at:
                payload["requested_at"] = existing_at
        else:
            # Pin and COMMIT before the request leaves Odoo, so a worker killed
            # mid-charge still leaves the reference behind for the retry.
            # flush_all() first: a bare cr.commit() does not flush pending ORM
            # writes, and without the flush the pin would never reach the DB.
            self._set_charge_ref(payload["reference"], payload.get("requested_at"))
            self.env.flush_all()
            self.env.cr.commit()
        return payload

    # ------------------------------------------------------------------
    # Recovery helpers
    # ------------------------------------------------------------------
    def _is_terminal_busy(self, response):
        return self._mh_response_matches(response, _BUSY_PHRASES)

    def _is_explicit_decline(self, response):
        if not response or self._is_approved(response) or self._is_terminal_busy(response):
            return False
        if not self._is_final_response(response):
            return False
        return self._mh_response_matches(response, _DECLINE_PHRASES)

    def _mh_response_matches(self, response, phrases):
        if not response:
            return False
        haystack = " ".join(
            str(response.get(key) or "")
            for key in (
                "Message",
                "ErrorMessage",
                "ResponseText",
                "Status",
                "status",
                "ResultCode",
                "result",
                "raw",
            )
        ).lower()
        return any(phrase in haystack for phrase in phrases)

    def _status_payload(self, reference, command, requested_at=None):
        payload = {"reference": reference, "command": command}
        if requested_at:
            # checkStatus derives the transaction date from requested_at; pass
            # the pinned timestamp so recovery works across a day boundary.
            payload["requested_at"] = requested_at
        return payload

    def _recover_charge_final(self, status_payload):
        """Poll checkStatus for ``status_payload['reference']`` until a POSITIVE
        result is seen (approved, or an explicit decline), or the deadline is
        hit. Returns the response dict on a positive result, else ``None``.

        ``None`` means "do not assume anything" - empty bodies, "not found",
        pending, busy and transient errors all return ``None``, so the caller
        keeps the pinned reference and asks for a manual check rather than
        resending.
        """
        self.ensure_one()
        payment_method = self.payment_method_id.sudo()
        started_at = time.monotonic()
        while time.monotonic() - started_at < _RECOVERY_DEADLINE_SECONDS:
            try:
                final = payment_method.proxy_payfacto_check_status(status_payload)
            except Exception:
                _logger.exception(
                    "PayFacto / 360 status recovery call errored for reference %s",
                    status_payload.get("reference"),
                )
                return None
            if self._is_approved(final):
                return final
            if self._is_explicit_decline(final):
                return final
            # pending / busy / ambiguous / not-found -> keep polling, never assume
            time.sleep(5)
        return None

    def _mh_recover(self, reference, command, requested_at=None):
        """Return ('approved'|'declined'|'unknown', response|None)."""
        final = self._recover_charge_final(
            self._status_payload(reference, command, requested_at)
        )
        if final is not None and self._is_approved(final):
            return "approved", final
        if final is not None and self._is_explicit_decline(final):
            return "declined", final
        return "unknown", None

    def _mh_stash_terminal_response(self, response):
        # The payment-routing layer stashes the live response so the Accounting
        # payment can record the card used; mirror it when we return a recovered
        # (status-check) response, which did not pass through that layer.
        if "mh_last_response_json" in self._fields:
            self.mh_last_response_json = json.dumps(response or {}, sort_keys=True)

    def _mh_unresolved_message(self, kind, reference):
        done = _("charged") if kind == "sale" else _("refunded")
        return _(
            "A PayFacto / 360 terminal transaction from a previous attempt is "
            "still unresolved (reference %(reference)s). The card MAY already "
            "have been %(done)s. Verify the transaction on the terminal / 360 "
            "batch before retrying - do not re-run the charge until you have "
            "confirmed whether it went through.",
            reference=reference or "",
            done=done,
        )

    def _mh_terminal_busy_message(self):
        return _(
            "Another PayFacto / 360 terminal charge is already in progress on "
            "this terminal. Wait for it to finish; if it does not complete, "
            "verify the transaction on the terminal / 360 batch before retrying."
        )

    # ------------------------------------------------------------------
    # Idempotent send
    # ------------------------------------------------------------------
    def _charge_terminal(self):
        return self._mh_idempotent_terminal("sale")

    def _refund_terminal(self):
        return self._mh_idempotent_terminal("refund")

    def _mh_super_terminal(self, kind):
        if kind == "sale":
            return super()._charge_terminal()
        return super()._refund_terminal()

    def _mh_idempotent_terminal(self, kind):
        self.ensure_one()
        # Serialize terminal access: only one Sale/Refund may leave Odoo per
        # terminal at a time, so concurrent requests can never both send or race
        # on the pinned reference.
        if not self._mh_acquire_terminal_lock():
            raise UserError(self._mh_terminal_busy_message())
        try:
            return self._mh_idempotent_terminal_locked(kind)
        finally:
            self._mh_release_terminal_lock()

    def _mh_idempotent_terminal_locked(self, kind):
        command = "Sale" if kind == "sale" else "Refund"

        existing = self._existing_charge_ref()
        if existing:
            # A pinned reference means a prior attempt sent (or tried to send)
            # this transaction and never confirmed the result. Recover it with a
            # status check - NEVER send a second transaction here unless the
            # processor POSITIVELY declined the pinned reference.
            outcome, final = self._mh_recover(
                existing, command, self._existing_charge_ref_at()
            )
            if outcome == "approved":
                self._mh_stash_terminal_response(final)
                return self._status_payload(existing, command), final
            if outcome == "declined":
                # Positively declined for this exact reference: no capture, so a
                # fresh send is safe. Clear and fall through.
                self._clear_charge_ref()
                self.env.flush_all()
                self.env.cr.commit()
            else:
                # Unknown: never assume "no charge". Keep the reference and ask
                # for a manual check.
                raise UserError(self._mh_unresolved_message(kind, existing))

        # Fresh send. _transaction_payload pins + commits a stable reference
        # before the request leaves; super() runs the base send and the routing
        # layer's response stash.
        try:
            payload, response = self._mh_super_terminal(kind)
        except Exception:
            _logger.exception(
                "PayFacto / 360 %s request failed; attempting status recovery",
                command,
            )
            reference = self._existing_charge_ref()
            if reference:
                outcome, final = self._mh_recover(
                    reference, command, self._existing_charge_ref_at()
                )
                if outcome == "approved":
                    self._mh_stash_terminal_response(final)
                    return self._status_payload(reference, command), final
            # Keep the pinned reference so a later retry can still recover, and
            # re-raise so the caller records a "verify" warning.
            raise

        if self._is_terminal_busy(response):
            # The terminal reports a transaction already in progress. When a
            # reference is pinned it is ours - recover it instead of failing.
            reference = self._existing_charge_ref() or (payload or {}).get("reference")
            _logger.info(
                "PayFacto / 360 %s returned terminal-busy; recovering reference %s",
                command,
                reference,
            )
            requested_at = (payload or {}).get("requested_at") or self._existing_charge_ref_at()
            outcome, final = self._mh_recover(reference, command, requested_at)
            if outcome == "approved":
                self._mh_stash_terminal_response(final)
                return payload, final
            raise UserError(self._mh_unresolved_message(kind, reference))

        return payload, response

    # ------------------------------------------------------------------
    # Clear the pinned reference on a final decline and on success
    # ------------------------------------------------------------------
    def _mark_charge_failed(self, message, response=None):
        result = super()._mark_charge_failed(message, response=response)
        # Any non-None response reaching this method is a DIRECT terminal
        # response for the reference we just sent this request (the recovery
        # branches never hand a non-approved response back to the caller - they
        # raise instead). A direct response that is final, not busy and not
        # approved is an authoritative decline of our own send: no capture, so
        # clear the pin and let the next attempt start fresh. A failure with no
        # response (request errored, result unknown) or a busy one KEEPS the pin
        # so a later retry can recover.
        if (
            response
            and self._is_final_response(response)
            and not self._is_approved(response)
            and not self._is_terminal_busy(response)
        ):
            self._clear_charge_ref()
            # Flush so the clear is in the DB before the caller's bare commit.
            self.env.flush_all()
        return result

    def _action_charge_with_option(self, posting_option):
        result = super()._action_charge_with_option(posting_option)
        # Reached only when the charge path completed without raising, i.e. the
        # charge is recorded and committed. Clear any residual pin (most paths
        # already cleared it through the account.move / sale.order write hook;
        # the deposit path records a customer payment instead of a charge-state
        # write, and is cleared here).
        self._clear_charge_ref()
        return result
