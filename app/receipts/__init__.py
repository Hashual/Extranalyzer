from app.receipts.base import ReceiptParser
from app.receipts.isolation import IsolatedParser
from app.receipts.superu import SuperUParser

# Toujours isolés : les tickets arrivent par e-mail, donc de n'importe qui.
PARSERS_RECEIPTS: list[ReceiptParser] = [IsolatedParser(SuperUParser())]
