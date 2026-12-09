/** @odoo-module **/

import { patch } from '@web/core/utils/patch';

import { PaymentForm } from '@payment/interactions/payment_form';

// AMH offline "custom" methods that need the redirect form submitted at the top
// window (they may also arrive with no server-rendered form, in which case we
// build a minimal one rather than let the core handler crash on a missing form).
// paypal_manual: PayPal (Manual) used interac_etransfer until it got its own method.
const OFFLINE_CUSTOM_METHODS = new Set(['interac_etransfer', 'net_30', 'paypal_manual']);

patch(PaymentForm.prototype, {
    _processRedirectFlow(providerCode, paymentOptionId, paymentMethodCode, processingValues) {
        if (providerCode === 'custom' && OFFLINE_CUSTOM_METHODS.has(paymentMethodCode)) {
            const div = document.createElement('div');
            div.innerHTML = processingValues.redirect_form_html || '';
            let redirectForm = div.querySelector('form');

            if (!redirectForm) {
                redirectForm = document.createElement('form');
                redirectForm.method = 'post';
                redirectForm.action = processingValues.api_url || '/payment/custom/process';

                const referenceInput = document.createElement('input');
                referenceInput.type = 'hidden';
                referenceInput.name = 'reference';
                referenceInput.value = processingValues.reference || '';
                redirectForm.appendChild(referenceInput);
            }

            redirectForm.setAttribute('id', 'o_payment_redirect_form');
            redirectForm.setAttribute('target', '_top');
            document.body.appendChild(redirectForm);
            redirectForm.submit();
            return;
        }

        return super._processRedirectFlow(...arguments);
    },
});
