from yrp.stock.dimensions import create_dimension_fields
from yrp.stock.secondary_stock_ledger import rebuild_secondary_ledger


def execute():
	"""Write Secondary Stock Ledger Entries for the stock already posted."""
	create_dimension_fields()
	rebuild_secondary_ledger()
