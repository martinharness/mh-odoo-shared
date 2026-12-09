# Martin Harness Payment Module

This is the single install target for Martin Harness payment workflows.

It includes:

- Velox credit-card card-on-file checkout and charge-at-shipping workflow.
- e-Transfer, Net 20, Net 30 and Due on Receipt offline website payment providers.
- Payment-term-to-payment-provider linking for website checkout.
- Per-provider control over whether checkout produces a confirmed sales order or a quotation.
- Document display of the selected payment term/payment method on quotes, sales orders, and invoices.
- Refund Overpayment: send a card overpayment back to the Velox card without a credit note.

## Business rule

The customer's Sales Payment Terms determine the non-card website payment option they see. Velox/Credit Card remains available to logged-in website customers whenever the Velox provider is enabled.

Examples:

- Credit Card term: customer sees Credit Card only.
- Interac e-Transfer term: customer sees Credit Card and e-Transfer.
- Wire Transfer term: customer sees Credit Card and Wire Transfer.
- Net 30 term: customer sees Credit Card and Net 30.

## Sales order vs quotation at checkout

Odoo's offline providers (anything built on `custom` / `wire_transfer`) always leave their
transaction in the `pending` state, and core Odoo only confirms a quotation once a transaction
reaches `authorized` or `done`. Out of the box that means every non-card checkout produces a
quotation waiting for payment.

`payment.provider` therefore carries a **Confirm Sales Order at Checkout**
(`mh_confirm_sale_order`) flag, on the provider form under *Configuration > Availability*:

- **ON** - the linked quotation is confirmed into a sales order as soon as the customer checks
  out, and only the order confirmation email is sent. Use this for approved credit terms
  (Net 15, Net 20, Net 30, Due on Receipt, Customer Direct Payment) where the order is cleared
  to ship before payment arrives. The transaction stays `pending` until accounting records the
  payment, so the receivable is still tracked.
- **OFF** - standard Odoo behaviour: the order stays a quotation until the payment is confirmed.
  Use this where payment is expected before fulfilment (e-Transfer, Wire Transfer, PayPal).

The flag has no effect on the Velox credit card flow, which confirms the order through its own
checkout controller and charges the card at shipping.

If an order cannot be confirmed automatically, the failure is logged, a note is posted in the
order's chatter, and the order is left as a quotation - the customer's checkout still succeeds.

## Refund Overpayment (Velox)

When an order shrinks after the card was charged, the extra money sits on the customer's account
as an unapplied credit on the card payment. A credit note is the wrong tool for that (nothing was
returned, so no sales or HST should be reversed), so this uses Odoo's own payment refund flow:

- **Where:** a **Refund Overpayment** button and a yellow banner on the invoice and the sales
  order, shown once one of their Velox card payments has money left over AND their orders are
  fully invoiced (or cancelled). A deposit waiting for its invoice is never offered. The standard
  **Refund** button on the card payment itself does the same thing.
- **Amount:** defaults to, and is capped at, the part of the payment not applied to invoices.
- **What happens:** Velox `type=refund` against the original transaction; the refund payment
  posts with *Outgoing Credit Card (Velox)* and memo `Velox refund <id>`, and is matched against
  the leftover credit so the customer's balance ends at zero.
- A decline marks the refund transaction in error and creates no payment. On a neutralized
  (staging) database the Velox call is refused and the whole refund rolls back.

Refunding money that paid for goods is a return: make a credit note and use **Charge / Refund
Velox Card** on it.

## Setup

1. Install or upgrade `Martin Harness Payment Module`.
2. Activate and publish the required payment providers.
3. Go to Accounting > Configuration > Payment Terms.
4. Link `Credit Card` to the Velox provider.
5. Link `Interac e-Transfer`, `Wire Transfer`, `Net 30`, or other terms to their website provider.
6. Tick **Confirm Sales Order at Checkout** on each credit-term provider. The providers shipped
   by this module (Net 20, Net 30, Due on Receipt) already have it set; providers created by hand
   in the database (Net 15, Customer Direct Payment Net 30, ...) must be ticked manually.
7. Set each customer's Sales Payment Terms normally.

The older `mh_velox_card_on_file` and `mh_interac_etransfer` modules have been superseded by this module.
