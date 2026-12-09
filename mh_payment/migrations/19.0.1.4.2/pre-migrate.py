import logging

_logger = logging.getLogger(__name__)


def migrate(cr, version):
    """Clear the noupdate flag on the core Send Quotation template.

    ``sale.email_template_edi_sale`` is loaded by the ``sale`` module inside a
    ``noupdate="1"`` block, so Odoo skips any override record for it on upgrade.
    This runs before mh_payment's data files load, so once the flag is cleared
    the module's ``data/quote_payment_email_template.xml`` record is applied in
    the same upgrade (and on every future upgrade).
    """
    cr.execute(
        """
        UPDATE ir_model_data
           SET noupdate = FALSE
         WHERE module = 'sale'
           AND name = 'email_template_edi_sale'
           AND model = 'mail.template'
        """
    )
    if cr.rowcount:
        _logger.info(
            "mh_payment: cleared noupdate on sale.email_template_edi_sale so the "
            "payment-method-aware quotation email override can apply."
        )
