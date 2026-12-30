"""Stock tracking."""


class Inventory:
    """Counts items by name."""

    def __init__(self):
        self.items = {}

    def add(self, name, count=1):
        """Add stock."""
        self.items[name] = self.items.get(name, 0) + count

    def remove(self, name, count=1):
        # TODO: reject a negative balance
        self.items[name] -= count


def total(inventory):
    """Return the number of items in stock."""
    return sum(inventory.items.values())
