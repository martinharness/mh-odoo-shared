import { _t } from "@web/core/l10n/translation";
import { AlertDialog } from "@web/core/confirmation_dialog/confirmation_dialog";
import { PaymentInterface } from "@point_of_sale/app/utils/payment/payment_interface";
import { register_payment_method } from "@point_of_sale/app/services/pos_store";

const { DateTime } = luxon;

export class PaymentPayFacto extends PaymentInterface {
    setup() {
        super.setup(...arguments);
        this.dialog = this.env.services.dialog;
    }

    get fastPayments() {
        return false;
    }

    sendPaymentRequest(uuid) {
        super.sendPaymentRequest(uuid);
        return this._pay(uuid);
    }

    sendPaymentCancel(order, uuid) {
        super.sendPaymentCancel(order, uuid);
        return this._cancel(order, uuid);
    }

    _selectedLine(uuid) {
        const order = this.pos.getOrder();
        return order.payment_ids.find((line) => line.uuid === uuid) || order.getSelectedPaymentline();
    }

    _reference(order, lineOrUuid) {
        const paymentUuid = typeof lineOrUuid === "string" ? lineOrUuid : lineOrUuid.uuid;
        return `${order.uuid}-${paymentUuid}`.replace(/[^a-zA-Z0-9_-]/g, "").slice(0, 64);
    }

    _invoiceNumber(order) {
        return (order.name || order.uuid || "").toString().slice(0, 32);
    }

    _salePayload(order, line) {
        return {
            reference: this._reference(order, line),
            order_uuid: order.uuid,
            payment_uuid: line.uuid,
            invoice_number: this._invoiceNumber(order),
            amount: line.amount,
            currency: this.pos.currency.name,
            requested_at: DateTime.now().toISO(),
        };
    }

    _cancelPayload(order, line, uuid) {
        return {
            reference: this._reference(order, uuid),
            order_uuid: order.uuid,
            payment_uuid: uuid,
            invoice_number: this._invoiceNumber(order),
            amount: line?.amount || 0,
            requested_at: DateTime.now().toISO(),
        };
    }

    async _pay(uuid) {
        const order = this.pos.getOrder();
        const line = this._selectedLine(uuid);
        if (!line) {
            return false;
        }
        if (line.amount <= 0) {
            this._showError(_t("PayFacto / 360 Payments can only process positive payment amounts."));
            line.setPaymentStatus("retry");
            return false;
        }
        line.setPaymentStatus("waitingCard");
        const payload = this._salePayload(order, line);
        try {
            const response = await this.pos.data.silentCall("pos.payment.method", "proxy_payfacto_sale", [
                [this.payment_method_id.id],
                payload,
            ]);
            const finalResponse = await this._ensureFinalResult(payload, response);
            return this._handleResponse(line, finalResponse);
        } catch (error) {
            line.setPaymentStatus("retry");
            this._showError(error.data?.message || error.message || _t("The PayFacto / 360 Payments request failed."));
            return false;
        }
    }

    async _cancel(order, uuid) {
        const line = order.payment_ids.find((paymentLine) => paymentLine.uuid === uuid);
        try {
            await this.pos.data.silentCall("pos.payment.method", "proxy_payfacto_cancel", [
                [this.payment_method_id.id],
                this._cancelPayload(order, line, uuid),
            ]);
            return true;
        } catch (error) {
            this._showError(
                error.data?.message ||
                    error.message ||
                    _t(
                        "The PayFacto / 360 Payments cancel request failed. Cancel the transaction on the terminal, then run Check Status before retrying."
                    )
            );
            return false;
        }
    }

    async _ensureFinalResult(payload, response) {
        let finalResponse = response;
        const delay = 5000;
        const startedAt = Date.now();
        while (this._isFinal(finalResponse) === false && Date.now() - startedAt < 180000) {
            await new Promise((resolve) => setTimeout(resolve, delay));
            finalResponse = await this.pos.data.silentCall("pos.payment.method", "proxy_payfacto_check_status", [
                [this.payment_method_id.id],
                payload,
            ]);
        }
        return finalResponse;
    }

    _isFinal(response) {
        if (!response || response.ResultFinal === undefined || response.ResultFinal === null) {
            return true;
        }
        return !(response.ResultFinal === false || response.ResultFinal?.toString?.().toLowerCase() === "false");
    }

    _handleResponse(line, response) {
        const resultCode = (response.ResultCode || response.status || response.result || "").toString().toLowerCase();
        const approved = resultCode === "approved" || resultCode === "success" || response.approved === true;
        if (!approved) {
            line.setPaymentStatus("retry");
            this._showError(
                response.Message ||
                    response.ErrorMessage ||
                    response.error ||
                    _t("PayFacto / 360 Payments did not approve the payment.")
            );
            return false;
        }

        const approvedAmount = Number(response.Amount ?? response.AmountString ?? line.amount);
        if (Number.isFinite(approvedAmount) && Math.abs(approvedAmount - line.amount) > 0.005) {
            line.setAmount(approvedAmount);
            this._showError(
                _t(
                    "Partial authorization approved for %s. Add another payment line for the remaining balance.",
                    this.env.utils.formatCurrency(approvedAmount)
                )
            );
        }

        line.transaction_id = response.RefID || response.transaction_id || "";
        line.card_type = response.CardType || response.PaymentMethod || "";
        line.cardholder_name = response.Name || "";
        line.payment_ref_no = response.AuthCode || "";
        if (response.receiptTerminal || response.merchantReceipt || response.receipt) {
            line.setReceiptInfo(response.receiptTerminal || response.merchantReceipt || response.receipt);
        }
        line.setPaymentStatus("done");
        return true;
    }

    _showError(message, title = _t("PayFacto / 360 Payments")) {
        this.dialog.add(AlertDialog, {
            title,
            body: message,
        });
    }
}

register_payment_method("payfacto", PaymentPayFacto);
