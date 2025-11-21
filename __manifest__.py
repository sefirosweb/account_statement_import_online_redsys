# -*- coding: utf-8 -*-
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

{
    "name": "Online Bank Statements: Redsys",
    "version": "16.0.1.0.3",
    "author": "Sefirosweb, Odoo Community Association (OCA)",
    "maintainers": ["alexey-pelykh"],
    "website": "https://github.com/OCA/bank-statement-import",
    "license": "AGPL-3",
    "category": "Accounting",
    "summary": "Online bank statements for Redsys",
    "depends": ["account_statement_import_online"],
    "data": [
        "views/online_bank_statement_provider.xml"
        ],
    "installable": True,
}
