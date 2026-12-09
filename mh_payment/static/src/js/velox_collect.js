(function () {
    "use strict";

    let collectConfigured = false;
    let collectLoading = false;

    function showError(message) {
        const errorBox = document.querySelector("#mh_velox_error");
        if (!errorBox) {
            alert(message);
            return;
        }
        errorBox.textContent = message;
        errorBox.classList.remove("d-none");
    }

    function setValue(form, name, value) {
        const input = form.querySelector(`input[name="${name}"]`);
        if (input) {
            input.value = value || "";
        }
    }

    function normalizeExpiry(value) {
        const digits = String(value || "").replace(/\D/g, "");
        if (digits.length >= 4) {
            return {
                month: digits.slice(0, 2),
                year: digits.slice(2),
            };
        }
        return {month: "", year: ""};
    }

    function veloxIframesLoaded() {
        return document.querySelector("#ccnumber iframe")
            || document.querySelector("#ccexp iframe")
            || document.querySelector("#cvv iframe");
    }

    function loadCollectJs(form) {
        if (window.CollectJS) {
            configureVeloxCollect();
            return;
        }

        if (collectLoading) {
            return;
        }

        const tokenizationKey = form.dataset.tokenizationKey;
        if (!tokenizationKey) {
            showError("Velox public tokenization key is missing.");
            return;
        }

        collectLoading = true;

        const script = document.createElement("script");
        script.type = "text/javascript";
        script.src = "https://velox.transactiongateway.com/token/Collect.js";
        script.setAttribute("data-tokenization-key", tokenizationKey);
        script.setAttribute("data-variant", "inline");
        script.setAttribute("data-payment-selector", "#mh_velox_save_card_button");

        script.onload = function () {
            collectLoading = false;
            configureVeloxCollect();
        };

        script.onerror = function () {
            collectLoading = false;
            showError("Velox Collect.js could not be loaded. Please refresh the page and try again.");
        };

        document.head.appendChild(script);
    }

    function configureVeloxCollect() {
        const form = document.querySelector("#mh_velox_collect_form");
        if (!form) {
            return;
        }

        if (!window.CollectJS) {
            loadCollectJs(form);
            return;
        }

        if (collectConfigured) {
            return;
        }

        collectConfigured = true;

        window.CollectJS.configure({
            paymentSelector: "#mh_velox_save_card_button",
            paymentType: "cc",
            variant: "inline",
            styleSniffer: true,
            fields: {
                ccnumber: {
                    selector: "#ccnumber",
                    title: "Card Number",
                    placeholder: "0000 0000 0000 0000",
                },
                ccexp: {
                    selector: "#ccexp",
                    title: "Card Expiration",
                    placeholder: "MM / YY",
                },
                cvv: {
                    display: "show",
                    selector: "#cvv",
                    title: "CVV",
                    placeholder: "CVV",
                },
            },
            fieldsAvailableCallback: function () {
                console.log("Velox Collect.js fields loaded.");
            },
            callback: function (response) {
                const token = response && (response.token || response.payment_token);
                if (!token) {
                    showError("Velox did not return a payment token. Please check the card details and try again.");
                    return;
                }

                const card = response.card || {};
                const cardNumber = String(card.number || card.masked_number || "");
                const digits = cardNumber.replace(/\D/g, "");
                const last4 = card.last4 || (digits.length >= 4 ? digits.slice(-4) : "");
                const expiry = normalizeExpiry(card.exp || card.expiration || card.expiry || "");

                setValue(form, "payment_token", token);
                setValue(form, "card_brand", card.type || card.brand || "");
                setValue(form, "card_last4", last4);
                setValue(form, "expiry_month", expiry.month);
                setValue(form, "expiry_year", expiry.year);

                form.submit();
            },
            validationCallback: function (field, status, message) {
                if (status === false && message) {
                    showError(message);
                }
            },
            timeoutDuration: 10000,
            timeoutCallback: function () {
                showError("Velox tokenization timed out. Please check the card details and try again.");
            },
        });

        window.setTimeout(function () {
            if (!veloxIframesLoaded()) {
                showError("Velox card fields did not load. Please refresh the page. If this continues, check that the public tokenization key is valid for this site.");
            }
        }, 3000);
    }

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", configureVeloxCollect);
    } else {
        configureVeloxCollect();
    }
})();
