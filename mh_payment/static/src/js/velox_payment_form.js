import { _t } from '@web/core/l10n/translation';
import { rpc, RPCError } from '@web/core/network/rpc';
import { patch } from '@web/core/utils/patch';

import { PaymentForm } from '@payment/interactions/payment_form';

patch(PaymentForm.prototype, {

    setup() {
        super.setup();
        this.veloxData = {};
        this.veloxCollectLoadPromise = null;
    },

    async _prepareInlineForm(providerId, providerCode, paymentOptionId, paymentMethodCode, flow) {
        if (providerCode !== 'velox') {
            await super._prepareInlineForm(...arguments);
            return;
        }
        if (flow === 'token') {
            return;
        }

        this._setPaymentFlow('direct');

        const radio = document.querySelector('input[name="o_payment_radio"]:checked');
        const inlineForm = this._getInlineForm(radio);
        const veloxForm = inlineForm?.querySelector('[name="o_velox_direct_form"]');
        if (!veloxForm) {
            this._displayErrorDialog(_t("Payment processing failed"), _t("The Velox card form could not be loaded."));
            return;
        }

        const tokenizationKey = veloxForm.dataset.veloxTokenizationKey;
        if (!tokenizationKey) {
            this._displayErrorDialog(_t("Payment processing failed"), _t("The Velox public tokenization key is missing."));
            return;
        }

        this.veloxData[paymentOptionId] = {
            form: veloxForm,
            providerId,
            tokenizationKey,
            configured: false,
            processingValues: null,
        };

        try {
            await this._veloxLoadCollectJs(tokenizationKey);
            this._veloxConfigureCollect(paymentOptionId);
        } catch {
            this.veloxCollectLoadPromise = null;
            this._displayErrorDialog(_t("Payment processing failed"), _t("Velox Collect.js could not be loaded. Please refresh the page and try again."));
        }
    },

    async _processDirectFlow(providerCode, paymentOptionId, paymentMethodCode, processingValues) {
        if (providerCode !== 'velox') {
            await super._processDirectFlow(...arguments);
            return;
        }

        const data = this.veloxData[paymentOptionId];
        if (!data || !data.configured || !window.CollectJS) {
            this._displayErrorDialog(_t("Payment processing failed"), _t("The Velox card fields are still loading. Please wait a moment and try again."));
            this._enableButton();
            return;
        }

        this._veloxClearInlineError(data);
        data.processingValues = processingValues;

        if (typeof window.CollectJS.startPaymentRequest === 'function') {
            window.CollectJS.startPaymentRequest();
        } else {
            data.form.querySelector(`#o_velox_tokenize_${data.providerId}`)?.click();
        }
    },

    _veloxLoadCollectJs(tokenizationKey) {
        if (window.CollectJS) {
            return Promise.resolve();
        }
        if (this.veloxCollectLoadPromise) {
            return this.veloxCollectLoadPromise;
        }

        this.veloxCollectLoadPromise = new Promise((resolve, reject) => {
            const script = document.createElement('script');
            script.type = 'text/javascript';
            script.src = 'https://velox.transactiongateway.com/token/Collect.js';
            script.setAttribute('data-tokenization-key', tokenizationKey);
            script.setAttribute('data-variant', 'inline');
            script.onload = () => resolve();
            script.onerror = () => reject(new Error('Velox Collect.js could not be loaded.'));
            document.head.appendChild(script);
        });
        return this.veloxCollectLoadPromise;
    },

    _veloxConfigureCollect(paymentOptionId) {
        const data = this.veloxData[paymentOptionId];
        if (!data || data.configured || !window.CollectJS) {
            return;
        }

        const fieldCss = {
            'border': '0',
            'outline': '0',
            'box-shadow': 'none',
            'font-size': '16px',
            'font-family': 'Arial, sans-serif',
            'height': '22px',
            'line-height': '22px',
            'padding': '0',
            'margin': '0',
            'width': '100%',
            'background-color': 'transparent',
        };

        window.CollectJS.configure({
            paymentSelector: `#o_velox_tokenize_${data.providerId}`,
            paymentType: 'cc',
            variant: 'inline',
            styleSniffer: false,
            customCss: fieldCss,
            focusCss: {
                'border': '0',
                'outline': '0',
                'box-shadow': 'none',
            },
            invalidCss: {
                'border': '0',
                'outline': '0',
                'box-shadow': 'none',
                'color': '#dc3545',
            },
            fields: {
                ccnumber: {
                    selector: `#o_velox_ccnumber_${data.providerId}`,
                    title: 'Card Number',
                    placeholder: '0000 0000 0000 0000',
                },
                ccexp: {
                    selector: `#o_velox_ccexp_${data.providerId}`,
                    title: 'Card Expiration',
                    placeholder: 'MM / YY',
                },
                cvv: {
                    display: 'show',
                    selector: `#o_velox_cvv_${data.providerId}`,
                    title: 'CVV',
                    placeholder: 'CVV',
                },
            },
            callback: response => this._veloxHandleResponse(paymentOptionId, response),
            validationCallback: (field, status, message) => {
                if (status === false && message) {
                    this._veloxShowInlineError(data, message);
                    this._enableButton();
                }
            },
            timeoutDuration: 10000,
            timeoutCallback: () => {
                this._veloxShowInlineError(data, _t("Velox tokenization timed out. Please check the card details and try again."));
                this._enableButton();
            },
        });
        data.configured = true;
    },

    async _veloxHandleResponse(paymentOptionId, response) {
        const data = this.veloxData[paymentOptionId];
        const processingValues = data?.processingValues;
        const token = response && (response.token || response.payment_token);
        if (!data || !processingValues || !token) {
            this._displayErrorDialog(_t("Payment processing failed"), _t("Velox did not return a payment token. Please check the card details and try again."));
            this._enableButton();
            return;
        }

        try {
            await this.waitFor(rpc('/payment/velox/payment', {
                reference: processingValues.reference,
                partner_id: processingValues.partner_id,
                access_token: processingValues.access_token,
                payment_token: token,
            }));
            window.location = '/payment/status';
        } catch (error) {
            if (error instanceof RPCError) {
                this._displayErrorDialog(_t("Payment processing failed"), error.data.message);
                this._enableButton();
            } else {
                return Promise.reject(error);
            }
        }
    },

    _veloxShowInlineError(data, message) {
        const errorBox = data?.form?.querySelector(`#o_velox_error_${data.providerId}`);
        if (!errorBox) {
            this._displayErrorDialog(_t("Payment processing failed"), message || '');
            return;
        }
        errorBox.textContent = message || '';
        errorBox.classList.remove('d-none');
    },

    _veloxClearInlineError(data) {
        const errorBox = data?.form?.querySelector(`#o_velox_error_${data.providerId}`);
        if (errorBox) {
            errorBox.textContent = '';
            errorBox.classList.add('d-none');
        }
    },

});
