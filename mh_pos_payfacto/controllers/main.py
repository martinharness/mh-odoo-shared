import json
import logging

from odoo import http
from odoo.http import request

_logger = logging.getLogger(__name__)


class PosPayFactoController(http.Controller):
    @http.route('/pos_payfacto/notification', type='jsonrpc', methods=['POST'], auth='public', csrf=False, save_session=False)
    def notification(self):
        data = json.loads(request.httprequest.data or b'{}')
        tpv_client = data.get('tpv_client') or data.get('client') or data.get('terminal_id')
        if not tpv_client:
            _logger.warning('Received PayFacto notification without a TPV client: %s', data)
            return request.make_json_response({'status': 'ignored'})
        payment_method = request.env['pos.payment.method'].sudo().search([
            ('use_payment_terminal', '=', 'payfacto'),
            ('payfacto_tpv_client', '=', tpv_client),
        ], limit=1)
        if not payment_method:
            _logger.warning('Received PayFacto notification for an unknown TPV client: %s', tpv_client)
            return request.make_json_response({'status': 'ignored'})
        payment_method.payfacto_latest_response = json.dumps(data)
        for config in payment_method.pos_config_ids:
            config._notify('PAYFACTO_LATEST_RESPONSE', config.id)
        return request.make_json_response({'status': 'accepted'})
