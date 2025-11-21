# -*- coding: utf-8 -*-
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl.html).

import pytz
import logging
import itertools
import dateutil.parser
import json, base64, hmac, hashlib, requests
from odoo import _, api, models, fields
from odoo.exceptions import UserError
from datetime import datetime
from Crypto.Cipher import DES3
from odoo.addons.decowood_integration.utils.cache_utils import get_cache, set_cache
from odoo.exceptions import ValidationError
from decimal import Decimal

_logger = logging.getLogger(__name__)

class OnlineBankStatementProviderRedsys(models.Model):
    _inherit = "online.bank.statement.provider"
    redsys_terminal = fields.Char(string="Redsys Terminal", help="Redsys Terminal identifier.", copy=False)
    redsys_fuc = fields.Char(string="Redsys FUC", help="Redsys FUC identifier.", copy=False)
    redsys_commerce_key_b64 = fields.Char(string="Redsys Commerce Key (Base64)", help="Redsys Commerce Key in Base64 format.", copy=False)
    redsys_import_failed_transactions = fields.Boolean(string="Import failed transactions", default=False, help="If enabled, transactions marked as failed will be imported.", copy=False)
    redsys_time_end_batch = fields.Char(string="Batch Closing Time", default="00:00:00", help="Batch closing time in HH:MM:SS format.", copy=False )

    @api.constrains('redsys_time_end_batch')
    def _check_time_format(self):
        for record in self:
            if record.redsys_time_end_batch:
                try:
                    datetime.strptime(record.redsys_time_end_batch, "%H:%M:%S")
                except ValueError:
                    raise ValidationError(_("The time format must be HH:MM:SS"))
                
    @api.model
    def _get_available_services(self):
        return super()._get_available_services() + [
            ("redsys", "Redsys"),
        ]

    def _obtain_statement_data(self, date_since, date_until):
        self.ensure_one()
        if self.service != "redsys":
            return super()._obtain_statement_data(
                date_since,
                date_until,
            ) 

        if date_since.tzinfo:
            date_since = date_since.astimezone(pytz.utc).replace(tzinfo=None)
        if date_until.tzinfo:
            date_until = date_until.astimezone(pytz.utc).replace(tzinfo=None)        

        transactions = self._redsys_get_transactions(date_since, date_until)
        if not transactions:
            return [], {"balance_start": None, "balance_end_real": None}
        
        lines = list(
            itertools.chain.from_iterable(
                map(lambda x: self._redsys_transaction_to_lines(x), transactions)
            )
        )    

        balance_end = self._redsys_get_balance_end(transactions)
        final_transaction = self._redsys_ad_final_transaction(balance_end, date_since)
        lines.append(final_transaction)

        return lines, {"balance_start": "0", "balance_end_real": "0"}
    
    def _redsys_get_balance_end(self, transactions):
        transactions_filtered = [tx for tx in transactions if self._redsys_get_transaction_state(tx) == "posted"]
        total = sum([Decimal(str(self._redsys_get_transaction_total_amount(tx))) for tx in transactions_filtered])
        return float(total)
    
    def _redsys_ad_final_transaction(self, total, date_since):
        unique_import_id = self._redsys_create_unique_id('FINAL', date_since)

        line = {
            "ref": '',
            "amount": -total,
            "date": date_since,
            "payment_ref": 'FINAL',
            "narration": 'Withdrawal of money',
            "unique_import_id": unique_import_id,
            "raw_data": json.dumps({
                'authorized': 'S',
            }),
        }

        return line

    def _redsys_create_unique_id(self,order,date):
        return f"{order}_{date}".replace(" ", "_").replace(":", "_").replace(".", "_")

    @api.model
    def _redsys_transaction_to_lines(self, transaction):
        unique_import_id = self._redsys_create_unique_id(transaction.get('order',''), transaction.get('date'))

        line = {
            "ref": '',
            "amount": str(self._redsys_get_transaction_total_amount(transaction)),
            "date": self._redsys_get_transaction_date(transaction),
            "payment_ref": transaction.get('order',''),
            "narration": transaction.get('productDescription'),
            "unique_import_id": unique_import_id,
            "raw_data": json.dumps(transaction),
        }
       
        lines = [line]
        return lines
    
    def _redsys_get_transaction_state(self, transaction):
        if transaction.get('authorized') == "S":
            return "posted"
        return "cancel"

    def _create_or_update_statement(self, data, statement_date_since, statement_date_until):
        statement = super()._create_or_update_statement(data, statement_date_since, statement_date_until)

        if self.service != "redsys":
            return statement

        for line in statement.line_ids:
            raw_data = json.loads(line.raw_data or '{}')
            state = self._redsys_get_transaction_state(raw_data)
            if state == 'cancel':
                if line.move_id and line.move_id.state != 'cancel':
                    line.move_id.button_cancel()
                    
        return statement

    def _redsys_get_transactions(self, date_since, date_until):
        self.ensure_one()

        # Validate that the time of date_until does not exceed the maximum configured time
        try:
            max_time = datetime.strptime(self.redsys_time_end_batch, "%H:%M:%S")
            today = datetime.now()
            max_time = max_time.replace(year=today.year, month=today.month, day=today.day)
        except ValueError:
            raise UserError(_("El formato de la hora de cierre batch debe ser HH:MM:SS"))
        if date_until >= max_time:
            raise UserError(_(
                "You cannot import orders after the batch closing time (%s) for today. Requested date: %s Max date: %s"
            ) % (self.redsys_time_end_batch, date_until.strftime("%Y-%m-%d %H:%M:%S"), max_time.strftime("%Y-%m-%d %H:%M:%S")))

        initial_date = date_since.strftime("%Y-%m-%d-%H.%M.%S")
        final_date = date_until.strftime("%Y-%m-%d-%H.%M.%S")

        data = self._redsys_retrieve("/v1/operations/search", initial_date, final_date)
        transactions = data.get('info', {}).get('data', {}).get('operations', [])

        if not self.redsys_import_failed_transactions:
            transactions = [tx for tx in transactions if self._redsys_get_transaction_state(tx) == "posted"]
        return transactions
    
    @api.model
    def _redsys_get_transaction_date(self, transaction):
        fecha_str = transaction["date"]
        fecha_dt = dateutil.parser.parse(fecha_str)
        local_tz = pytz.timezone(self.tz)
        fecha_dt_local = local_tz.localize(fecha_dt)
        return fecha_dt_local
    
    @api.model
    def _redsys_get_transaction_total_amount(self, transaction):
        if transaction.get('transactionType') == '0':
            return transaction.get('amount','0')
        if transaction.get('transactionType') == '3':
            return str(-(float(transaction.get('amount', 0))))
            
        raise UserError(_("Unsupported transaction type: %s") % transaction.get('transactionType'))

    @api.model
    def _redsys_retrieve(self, endpoint, initial_date, final_date):
        api_base = self.api_base or "https://apis.redsys.es/acquirement/commerces-channel/no-presencial"
        url = api_base + endpoint

        if not self.username:
            raise UserError(_("No RedsysClientId specified!"))
        
        if not self.password:
            raise UserError(_("No RedsysClientSecret specified!"))

        if not self.redsys_fuc:
            raise UserError(_("No Redsys FUC specified! Please configure FUC."))
        
        if not self.redsys_terminal:
            raise UserError(_("No Redsys Terminal specified! Please configure Terminal."))
        
        if not self.redsys_commerce_key_b64:
            raise UserError(_("No Redsys Commerce Key specified! Please configure Commerce Key."))

        hash_input = {
            "endpoint": endpoint,
            "initial_date": initial_date,
            "final_date": final_date,
            "fuc": self.redsys_fuc,
            "terminal": self.redsys_terminal,
            "commerce_key_b64": self.redsys_commerce_key_b64,
            "username": self.username,
            "password": self.password,
        }

        params_hash = hashlib.md5(json.dumps(hash_input, sort_keys=True).encode()).hexdigest()
        key = f"{self.id}_redsys_retrieve_{params_hash}"
        cached_data = get_cache(key)
        if cached_data is not None:
            return cached_data
        
        id_tx = datetime.now().strftime("%Y%m%d%H%M%S")
        params = self.get_all_redsys_operations(self.redsys_fuc, self.redsys_terminal, id_tx, initial_date, final_date, self.redsys_commerce_key_b64)

        headers = {
            'Content-Type': 'application/json',
            'RedsysClientId': self.username,
            'RedsysClientSecret': self.password,
        }
                
        try:
            response = requests.post(url, json=params, headers=headers, timeout=30)
            response.raise_for_status()
            response_data = response.json()
            if response_data.get('info').get('result').get('code') != 2000:
                raise UserError(
                    _("Redsys API returned an error!\nURL: %s\nResponse: %s") % (
                        response.url,
                        response.text
                    )
                )

        except requests.exceptions.HTTPError as e:
            raise UserError(
                _("Redsys API error!\nURL: %s\nHTTP code: %s\nResponse: %s") % (
                    response.url,
                    response.status_code,
                    response.text
                )
            )
        
        set_cache(key, response_data)
        return response_data


    def get_all_redsys_operations(self, fuc: str, terminal: str, id_transaction_12an: str, initial_date: str, final_date: str, commerce_key_b64: str ) -> dict:
            keys_order = ["fuc", "terminal", "idTransaction", "initialDate", "finalDate"]
            data = {
                "fuc": str(fuc),
                "terminal": str(terminal),
                "idTransaction": str(id_transaction_12an),
                "initialDate": str(initial_date),
                "finalDate": str(final_date),
            }
            json_stable = self.stable_json_string(data, keys_order)

            key = base64.b64decode(commerce_key_b64)
            try:
                key = DES3.adjust_key_parity(key)
            except Exception:
                pass
            iv = b"\x00" * 8
            cipher = DES3.new(key, DES3.MODE_CBC, iv=iv)
            per_op_key = cipher.encrypt(self.zero_pad(id_transaction_12an.encode("utf-8"), 8))

            mac = hmac.new(per_op_key, json_stable.encode("utf-8"), hashlib.sha256).digest()
            signature_b64 = base64.b64encode(mac).decode("ascii")

            return {
                "info": {"data": data},
                "signatureData": {"signatureType": "HMAC_SHA256_V1", "signature": signature_b64},
            }
    

    def zero_pad(self,b: bytes, block: int = 8) -> bytes:
        r = len(b) % block
        return b if r == 0 else b + b"\x00" * (block - r)
    
    def stable_json_string(self,data: dict, keys_in_order: list[str]) -> str:
        # Serializa con orden fijo y todos los valores como string (lo que se firma = lo que se envía)
        parts = []
        for k in keys_in_order:
            v = "" if data.get(k) is None else str(data[k])
            parts.append(f'"{k}":{json.dumps(v)}')
        return "{" + ",".join(parts) + "}"